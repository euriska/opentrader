"""
Scheduler Jobs
Each job publishes a trigger message to the appropriate Redis stream.
Agents consume triggers and execute their tasks.
"""

import functools
import json
import time as _time

import redis.asyncio as aioredis
import structlog

from shared.redis_client import STREAMS
from .calendar import (
    is_market_open, is_active_session, is_trading_day,
    now_et, minutes_to_open,
)

log = structlog.get_logger("scheduler.jobs")

JOB_ERRORS_KEY = "scheduler:job_errors"


async def record_job_error(redis: aioredis.Redis, job_name: str, error: str):
    """Push an error entry; entries auto-expire after 1 hour via score."""
    now = _time.time()
    await redis.zadd(JOB_ERRORS_KEY, {f"{now}:{job_name}:{error[:80]}": now})
    # Trim entries older than 1 hour
    await redis.zremrangebyscore(JOB_ERRORS_KEY, 0, now - 3600)


def tracked(fn):
    """Decorator: record last_run/last_status/run_count in Redis on every execution."""
    @functools.wraps(fn)
    async def wrapper(redis, *args, **kwargs):
        # Strip "job_" prefix to match the APScheduler job ID used in _publish_jobs
        job_id  = fn.__name__[4:] if fn.__name__.startswith("job_") else fn.__name__
        job_key = f"scheduler:job:{job_id}"
        now_iso = now_et().isoformat()
        error_str = None
        try:
            result = await fn(redis, *args, **kwargs)
            status = "ok"
            return result
        except Exception as e:
            status = "error"
            error_str = str(e)
            log.error("scheduler.job_error", job=fn.__name__, error=error_str)
            try:
                await record_job_error(redis, fn.__name__, error_str)
            except Exception:
                pass
            raise
        finally:
            try:
                raw = await redis.get(job_key)
                rec = json.loads(raw) if raw else {}
                rec["last_run"]    = now_iso
                rec["last_status"] = status
                rec["run_count"]   = rec.get("run_count", 0) + 1
                if error_str is not None:
                    rec["last_error"] = error_str
                elif "last_error" in rec:
                    del rec["last_error"]
                await redis.set(job_key, json.dumps(rec), ex=3600)
            except Exception:
                pass
    return wrapper


async def trigger(redis: aioredis.Redis, job_name: str, payload: dict = None):
    """Publish a job trigger to system.commands stream."""
    await redis.xadd(
        STREAMS["commands"],
        {
            "command":  "trigger",
            "job":      job_name,
            "ts_et":    now_et().isoformat(),
            "payload":  str(payload or {}),
            "issued_by": "scheduler",
        },
        maxlen=1000,
    )
    log.info("scheduler.trigger", job=job_name)


# ── Market session jobs ───────────────────────────────────────────────────────

@tracked
async def job_scrape_ovtlyr(redis: aioredis.Redis):
    """Trigger OVTLYR market scanner. Only fires during active session."""
    if not is_active_session():
        log.debug("scheduler.skip", job="scrape_ovtlyr", reason="market_closed")
        return
    await trigger(redis, "scrape_ovtlyr", {"source": "ovtlyr"})


@tracked
async def job_scrape_position_intel(redis: aioredis.Redis):
    """Scrape OVTLYR dashboard for each open position. Active session only."""
    if not is_active_session():
        log.debug("scheduler.skip", job="scrape_position_intel", reason="market_closed")
        return
    await trigger(redis, "scrape_position_intel", {"source": "ovtlyr"})


@tracked
async def job_scrape_sentiment(redis: aioredis.Redis):
    """Trigger all sentiment scrapers (WSB, SeekingAlpha, Yahoo). Active session only."""
    if not is_active_session():
        log.debug("scheduler.skip", job="scrape_sentiment", reason="market_closed")
        return
    await trigger(redis, "scrape_wsb",       {"source": "wsb"})
    await trigger(redis, "scrape_seekalpha", {"source": "seekalpha"})
    await trigger(redis, "scrape_yahoo",     {"source": "yahoo"})
    await trigger(redis, "scrape_assetfeed", {"source": "assetfeed"})


@tracked
async def job_score_ticker_sentiment(redis: aioredis.Redis):
    """Score F&G sentiment for open positions + OVTLYR signal tickers. Runs after close."""
    if not is_trading_day():
        log.debug("scheduler.skip", job="score_ticker_sentiment", reason="not_trading_day")
        return
    await trigger(redis, "score_ticker_sentiment", {})


@tracked
async def job_predict(redis: aioredis.Redis):
    """Trigger predictor signal generation. Only during market hours."""
    if not is_market_open():
        log.debug("scheduler.skip", job="predict", reason="market_closed")
        return
    await trigger(redis, "run_predictor", {})


@tracked
async def job_predict_10am(redis: aioredis.Redis):
    """Scheduled predictor run at 10:00 ET. Obeys daily limit and enabled flag."""
    enabled = await redis.get("config:predictor:schedule_10am")
    if enabled is not None and enabled.lower() in ("false", "0", "no"):
        log.debug("scheduler.skip", job="predict_10am", reason="disabled")
        return
    if not is_market_open():
        log.debug("scheduler.skip", job="predict_10am", reason="market_closed")
        return
    await trigger(redis, "run_predictor", {})


@tracked
async def job_predict_2pm(redis: aioredis.Redis):
    """Scheduled predictor run at 14:00 ET. Obeys daily limit and enabled flag."""
    enabled = await redis.get("config:predictor:schedule_2pm")
    if enabled is not None and enabled.lower() in ("false", "0", "no"):
        log.debug("scheduler.skip", job="predict_2pm", reason="disabled")
        return
    if not is_market_open():
        log.debug("scheduler.skip", job="predict_2pm", reason="market_closed")
        return
    await trigger(redis, "run_predictor", {})


@tracked
async def job_heartbeat_check(redis: aioredis.Redis):
    """Trigger orchestrator to log a watchdog status summary."""
    await trigger(redis, "watchdog_status", {})


# ── Market open / close jobs ──────────────────────────────────────────────────

async def _job_notify_enabled(redis: aioredis.Redis, job_id: str) -> bool:
    """Return True if notifications are enabled for this job (default: True)."""
    import json as _json
    raw = await redis.get(f"scheduler:job:{job_id}")
    if not raw:
        return True
    try:
        rec = _json.loads(raw)
        return rec.get("notify", True)
    except Exception:
        return True


@tracked
async def job_market_open(redis: aioredis.Redis):
    """Fires at 09:30 ET on trading days."""
    if not is_trading_day():
        return
    log.info("scheduler.market_open")
    await trigger(redis, "market_open", {
        "date": now_et().date().isoformat(),
    })
    if await _job_notify_enabled(redis, "market_open"):
        await redis.xadd(
            STREAMS["commands"],
            {
                "command":   "notify",
                "channel":   "all",
                "message":   f"Market open — {now_et().date().isoformat()}",
                "issued_by": "scheduler",
            },
            maxlen=500,
        )


@tracked
async def job_market_close(redis: aioredis.Redis):
    """Fires at 16:00 ET on trading days."""
    if not is_trading_day():
        return
    log.info("scheduler.market_close")
    await trigger(redis, "market_close", {
        "date": now_et().date().isoformat(),
    })
    if await _job_notify_enabled(redis, "market_close"):
        await redis.xadd(
            STREAMS["commands"],
            {
                "command":   "notify",
                "channel":   "all",
                "message":   f"Market closed — {now_et().date().isoformat()}",
                "issued_by": "scheduler",
            },
            maxlen=500,
        )


@tracked
async def job_eod_report(redis: aioredis.Redis):
    """Fires at 16:05 ET — triggers EOD report agent."""
    if not is_trading_day():
        return
    log.info("scheduler.eod_report")
    await trigger(redis, "eod_report", {
        "date":     now_et().date().isoformat(),
        "channels": ["agentmail", "telegram", "discord"],
    })


@tracked
async def job_pre_market_prep(redis: aioredis.Redis):
    """Fires at 09:00 ET — warm up scrapers before open."""
    if not is_trading_day():
        return
    log.info("scheduler.pre_market_prep")
    await trigger(redis, "pre_market_prep", {
        "minutes_to_open": minutes_to_open(),
    })


# ── Options report ───────────────────────────────────────────────────────────

@tracked
async def job_options_report(redis: aioredis.Redis):
    """Fires at 13:00 ET on trading days — emails the daily options positions report."""
    if not is_trading_day():
        log.debug("scheduler.skip", job="options_report", reason="not_trading_day")
        return
    import json as _json
    raw = await redis.get("scheduler:job:options_report")
    if raw:
        try:
            rec = _json.loads(raw)
            if not rec.get("enabled", True):
                log.info("scheduler.skip", job="options_report", reason="disabled_by_toggle")
                return
        except Exception:
            pass
    import os as _os
    import aiohttp as _aiohttp
    webui_url  = _os.getenv("WEBUI_INTERNAL_URL", "http://ot-webui:8080")
    token      = _os.getenv("WEBUI_TOKEN", "opentrader")
    log.info("scheduler.options_report")
    try:
        async with _aiohttp.ClientSession() as s:
            async with s.post(
                f"{webui_url}/api/options/report/email/auto?token={token}",
                timeout=_aiohttp.ClientTimeout(total=60),
            ) as resp:
                body = await resp.json(content_type=None)
                if resp.status == 200:
                    log.info("scheduler.options_report_sent", message=body.get("message"))
                else:
                    log.error("scheduler.options_report_failed", status=resp.status, detail=body.get("detail"))
    except Exception as e:
        log.error("scheduler.options_report_error", error=str(e))


# ── NAV snapshot + daily loss reset ──────────────────────────────────────────

@tracked
async def job_eod_nav_snapshot(redis: aioredis.Redis):
    """Fires at 16:10 ET — captures EOD portfolio NAV from broker gateway into DB."""
    if not is_trading_day():
        log.debug("scheduler.skip", job="eod_nav_snapshot", reason="not_trading_day")
        return
    import os as _os
    import aiohttp as _aiohttp
    webui_url = _os.getenv("WEBUI_INTERNAL_URL", "http://ot-webui:8080")
    token     = _os.getenv("WEBUI_TOKEN", "opentrader")
    try:
        async with _aiohttp.ClientSession() as s:
            async with s.post(
                f"{webui_url}/api/portfolio/snapshot?token={token}",
                timeout=_aiohttp.ClientTimeout(total=60),
            ) as resp:
                body = await resp.json(content_type=None)
                if resp.status == 200:
                    log.info("scheduler.eod_nav_snapshot_ok", saved=body.get("saved", 0))
                else:
                    log.error("scheduler.eod_nav_snapshot_failed",
                              status=resp.status, detail=body.get("detail"))
    except Exception as e:
        log.error("scheduler.eod_nav_snapshot_error", error=str(e))


@tracked
async def job_daily_loss_reset(redis: aioredis.Redis):
    """Fires at 09:30 ET (market open) — resets intraday loss counter in Redis."""
    if not is_trading_day():
        log.debug("scheduler.skip", job="daily_loss_reset", reason="not_trading_day")
        return
    date_str = now_et().date().isoformat()
    await redis.set("trading:daily_loss_usd", "0.0", ex=86400)
    await redis.set("trading:daily_loss_date", date_str, ex=86400)
    log.info("scheduler.daily_loss_reset", date=date_str)


# ── Maintenance jobs ──────────────────────────────────────────────────────────

@tracked
async def job_daily_summary(redis: aioredis.Redis):
    """Fires at 08:00 ET — logs what's scheduled for today."""
    trading = is_trading_day()
    log.info(
        "scheduler.daily_summary",
        trading_day     = trading,
        date            = now_et().date().isoformat(),
        minutes_to_open = minutes_to_open() if trading else -1,
    )
    if trading:
        await redis.xadd(
            STREAMS["commands"],
            {
                "command":   "notify",
                "channel":   "telegram",
                "message":   (
                    f"Good morning — trading day ahead.\n"
                    f"Market opens in {minutes_to_open()} minutes."
                ),
                "issued_by": "scheduler",
            },
            maxlen=500,
        )


# ── Feature 1: Intraday NAV snapshot + history pruning ───────────────────────

@tracked
async def job_intraday_nav_snapshot(redis: aioredis.Redis):
    """Fires every 30m during market hours — captures intraday portfolio NAV."""
    if not is_active_session():
        log.debug("scheduler.skip", job="intraday_nav_snapshot", reason="market_closed")
        return
    import os as _os
    import aiohttp as _aiohttp
    webui_url = _os.getenv("WEBUI_INTERNAL_URL", "http://ot-webui:8080")
    token     = _os.getenv("WEBUI_TOKEN", "opentrader")
    try:
        async with _aiohttp.ClientSession() as s:
            async with s.post(
                f"{webui_url}/api/portfolio/intraday-snapshot?token={token}",
                timeout=_aiohttp.ClientTimeout(total=60),
            ) as resp:
                body = await resp.json(content_type=None)
                if resp.status == 200:
                    log.info("scheduler.intraday_nav_snapshot_ok", saved=body.get("saved", 0))
                else:
                    log.error("scheduler.intraday_nav_snapshot_failed",
                              status=resp.status, detail=body.get("detail"))
    except Exception as e:
        log.error("scheduler.intraday_nav_snapshot_error", error=str(e))


@tracked
async def job_prune_portfolio_history(redis: aioredis.Redis):
    """Fires nightly — compresses intraday NAV into tiered buckets and prunes old rows."""
    import os as _os
    import aiohttp as _aiohttp
    webui_url = _os.getenv("WEBUI_INTERNAL_URL", "http://ot-webui:8080")
    token     = _os.getenv("WEBUI_TOKEN", "opentrader")
    try:
        async with _aiohttp.ClientSession() as s:
            async with s.post(
                f"{webui_url}/api/portfolio/prune-history?token={token}",
                timeout=_aiohttp.ClientTimeout(total=120),
            ) as resp:
                body = await resp.json(content_type=None)
                if resp.status == 200:
                    log.info("scheduler.prune_portfolio_history_ok", deleted=body.get("deleted", 0))
                else:
                    log.error("scheduler.prune_portfolio_history_failed",
                              status=resp.status, detail=body.get("detail"))
    except Exception as e:
        log.error("scheduler.prune_portfolio_history_error", error=str(e))


@tracked
async def job_fire_monthly_snapshot(redis: aioredis.Redis):
    """Fires on the 1st of each month — captures the FIRE (SnapTrade) portfolio's
    total position value for the Positions dashboard's monthly value chart."""
    import os as _os
    import aiohttp as _aiohttp
    webui_url = _os.getenv("WEBUI_INTERNAL_URL", "http://ot-webui:8080")
    token     = _os.getenv("WEBUI_TOKEN", "opentrader")
    try:
        async with _aiohttp.ClientSession() as s:
            async with s.post(
                f"{webui_url}/api/equities/fire-monthly-snapshot?token={token}",
                timeout=_aiohttp.ClientTimeout(total=60),
            ) as resp:
                body = await resp.json(content_type=None)
                if resp.status == 200:
                    log.info("scheduler.fire_monthly_snapshot_ok", total_value=body.get("total_value"))
                else:
                    log.error("scheduler.fire_monthly_snapshot_failed",
                              status=resp.status, detail=body.get("detail"))
    except Exception as e:
        log.error("scheduler.fire_monthly_snapshot_error", error=str(e))


@tracked
async def job_fire_daily_snapshot(redis: aioredis.Redis):
    """Fires once a day — captures the FIRE (SnapTrade) portfolio's total position
    value for the Positions dashboard's 90-day daily value chart."""
    import os as _os
    import aiohttp as _aiohttp
    webui_url = _os.getenv("WEBUI_INTERNAL_URL", "http://ot-webui:8080")
    token     = _os.getenv("WEBUI_TOKEN", "opentrader")
    try:
        async with _aiohttp.ClientSession() as s:
            async with s.post(
                f"{webui_url}/api/equities/fire-daily-snapshot?token={token}",
                timeout=_aiohttp.ClientTimeout(total=60),
            ) as resp:
                body = await resp.json(content_type=None)
                if resp.status == 200:
                    log.info("scheduler.fire_daily_snapshot_ok", total_value=body.get("total_value"))
                else:
                    log.error("scheduler.fire_daily_snapshot_failed",
                              status=resp.status, detail=body.get("detail"))
    except Exception as e:
        log.error("scheduler.fire_daily_snapshot_error", error=str(e))


# ── Feature 3: ETF flow scraping ─────────────────────────────────────────────

@tracked
async def job_scrape_etf_flows(redis: aioredis.Redis):
    """Trigger ETF flow scraper — once per day after market close."""
    if not is_trading_day():
        log.debug("scheduler.skip", job="scrape_etf_flows", reason="not_trading_day")
        return
    await trigger(redis, "scrape_etf_flows", {"source": "etf_flows"})


# ── Feature 4: Macro regime scraping ─────────────────────────────────────────

@tracked
async def job_scrape_macro_regime(redis: aioredis.Redis):
    """Trigger macro regime snapshot — once per day after market close."""
    if not is_trading_day():
        log.debug("scheduler.skip", job="scrape_macro_regime", reason="not_trading_day")
        return
    await trigger(redis, "scrape_macro_regime", {"source": "macro_regime"})


# ── Feature 5: Alpha Vantage news sentiment ───────────────────────────────────

@tracked
async def job_risk_clustering(redis: aioredis.Redis):
    """Trigger weekly stock risk clustering — Monday pre-market."""
    await trigger(redis, "run_risk_clustering", {})


@tracked
async def job_scrape_news_sentiment(redis: aioredis.Redis):
    """Trigger Alpha Vantage news sentiment scraper — every 30m during active session."""
    if not is_active_session():
        log.debug("scheduler.skip", job="scrape_news_sentiment", reason="market_closed")
        return
    await trigger(redis, "scrape_news_sentiment", {"source": "alphavantage"})


@tracked
async def job_scrape_eodhd_news(redis: aioredis.Redis):
    """Trigger EODHD per-ticker news scraper — every 30m during session + once after close."""
    await trigger(redis, "scrape_eodhd_news", {})


@tracked
async def job_scrape_finnhub_insider(redis: aioredis.Redis):
    """Trigger Finnhub insider transactions + sentiment scraper — daily after close."""
    await trigger(redis, "scrape_finnhub_insider", {})


# ── Feature 7: Trending symbols update ───────────────────────────────────────

@tracked
async def job_update_trending_symbols(redis: aioredis.Redis):
    """Recompute trending symbols from signal frequency + OVTLYR + positions."""
    if not is_active_session():
        log.debug("scheduler.skip", job="update_trending_symbols", reason="market_closed")
        return
    import os as _os
    import aiohttp as _aiohttp
    webui_url = _os.getenv("WEBUI_INTERNAL_URL", "http://ot-webui:8080")
    token     = _os.getenv("WEBUI_TOKEN", "opentrader")
    try:
        async with _aiohttp.ClientSession() as s:
            async with s.post(
                f"{webui_url}/api/market/trending/refresh?token={token}",
                timeout=_aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status == 200:
                    body = await resp.json(content_type=None)
                    log.info("scheduler.trending_symbols_ok", count=body.get("count", 0))
    except Exception as e:
        log.error("scheduler.trending_symbols_error", error=str(e))


# ── Market Data Gateway jobs ──────────────────────────────────────────────────

@tracked
async def job_market_data_warmup(redis: aioredis.Redis):
    """Warm market data cache for all active tickers — 9:00 AM ET pre-open."""
    import os as _os, aiohttp as _aiohttp
    from shared.assignments import load_active_assignments
    url = _os.getenv("MARKET_DATA_URL", "http://ot-market-data:8090")
    try:
        assignments = load_active_assignments("equity") + load_active_assignments("etf")
        tickers = list({a["ticker"] for a in assignments})
        async with _aiohttp.ClientSession() as s:
            await s.post(f"{url}/warm", json={"tickers": tickers},
                         timeout=_aiohttp.ClientTimeout(total=10))
        log.info("scheduler.market_data_warmup", count=len(tickers))
    except Exception as e:
        log.error("scheduler.market_data_warmup_error", error=str(e))


@tracked
async def job_market_data_eod_refresh(redis: aioredis.Redis):
    """Refresh fundamentals/earnings/dividends cache after market close — 4:45 PM ET."""
    import os as _os, aiohttp as _aiohttp
    url = _os.getenv("MARKET_DATA_URL", "http://ot-market-data:8090")
    try:
        async with _aiohttp.ClientSession() as s:
            await s.post(f"{url}/probe", timeout=_aiohttp.ClientTimeout(total=30))
        log.info("scheduler.market_data_eod_refresh")
    except Exception as e:
        log.error("scheduler.market_data_eod_refresh_error", error=str(e))


@tracked
async def job_market_data_probe(redis: aioredis.Redis):
    """Re-probe all connectors to refresh capability map — every 30m."""
    import os as _os, aiohttp as _aiohttp
    url = _os.getenv("MARKET_DATA_URL", "http://ot-market-data:8090")
    try:
        async with _aiohttp.ClientSession() as s:
            resp = await s.post(f"{url}/probe", timeout=_aiohttp.ClientTimeout(total=60))
            if resp.status == 200:
                body = await resp.json(content_type=None)
                log.info("scheduler.market_data_probe", changes=len(body.get("changes", {})))
    except Exception as e:
        log.error("scheduler.market_data_probe_error", error=str(e))


@tracked
async def job_dca_run(redis: aioredis.Redis):
    """Fires at 09:45 ET on trading days — executes any DCA schedules due today."""
    if not is_trading_day():
        log.debug("scheduler.skip", job="dca_run", reason="not_trading_day")
        return
    import os as _os, aiohttp as _aiohttp
    webui_url = _os.getenv("WEBUI_INTERNAL_URL", "http://ot-webui:8080")
    token     = _os.getenv("WEBUI_TOKEN", "opentrader")
    try:
        async with _aiohttp.ClientSession() as s:
            async with s.post(
                f"{webui_url}/api/portfolio-groups/dca/run-all?token={token}",
                timeout=_aiohttp.ClientTimeout(total=120),
            ) as resp:
                body = await resp.json(content_type=None)
                if resp.status == 200:
                    log.info("scheduler.dca_run", executed_groups=body.get("executed_groups", 0))
                else:
                    log.error("scheduler.dca_run_failed", status=resp.status,
                              detail=body.get("detail"))
    except Exception as e:
        log.error("scheduler.dca_run_error", error=str(e))
