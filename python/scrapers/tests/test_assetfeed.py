"""AssetFeed feeder tests. All API replies are mocked; no network, no Redis."""
import asyncio
import importlib
import json
import sys
import types
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

# CI installs only pytest, so stand in for runtime packages that are absent.
for name in ("structlog", "redis", "redis.asyncio", "aiohttp"):
    try:
        importlib.import_module(name)
    except ImportError:
        sys.modules[name] = MagicMock()
try:
    importlib.import_module("shared.base_agent")   # needs pydantic
except ImportError:
    class BaseAgent:
        def __init__(self, name):
            self.redis = None

    sys.modules["shared.base_agent"] = types.ModuleType("shared.base_agent")
    sys.modules["shared.base_agent"].BaseAgent = BaseAgent

from aggregator.combiner import build_intelligence  # noqa: E402
from aggregator.main import AggregatorAgent  # noqa: E402
from scrapers.assetfeed import main as feeder  # noqa: E402
from scrapers.assetfeed import scraper  # noqa: E402

END = date.today() - timedelta(days=2)
DAYS = [(END - timedelta(days=6 - i)).isoformat() for i in range(7)]


def reply(values):
    series = [{"date": d, "value": v} for d, v in zip(DAYS, values)]
    return {"success": True, "data": {"series": series}, "meta": None}


MENTIONS = [40, 55, 61, 12, 9, 48, 52]
INDEX = [44, 51, 58, 47, 49, 62, 66]


class FakeResponse:
    def __init__(self, status, body):
        self.status, self.body = status, body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self.body


class FakeSession:
    """Answers get_chart_data from a {(ticker, kind): (status, body)} table."""

    def __init__(self, table=None):
        self.table = table or {}
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params), dict(headers)))
        default = (200, reply(MENTIONS if params["kind"] == "mentions" else INDEX))
        return FakeResponse(*self.table.get((params["identifier"], params["kind"]), default))


class FakeRedis:
    def __init__(self):
        self.hashes, self.values, self.ticks = {}, {}, []

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ex=None):
        self.values[key] = value

    async def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value

    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    async def hkeys(self, key):
        return list(self.hashes.get(key, {}))

    async def expire(self, key, ttl):
        pass

    async def xadd(self, stream, fields, maxlen=None):
        self.ticks.append(fields)


def make_agent(monkeypatch, session, tickers="AAPL", **env):
    monkeypatch.setenv("ASSETFEED_API_KEY", "test-key")
    monkeypatch.setenv("ASSETFEED_TICKERS", tickers)
    monkeypatch.delenv("ASSETFEED_MAX_TICKERS", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(scraper, "open_session", lambda: session)
    agent = feeder.AssetFeedScraperAgent()
    agent.redis = FakeRedis()
    return agent


# ── request and parsing ──────────────────────────────────────────────────────

def test_request_asks_for_seven_days_with_bearer_key():
    session = FakeSession()
    asyncio.run(scraper.fetch_reading(session, "test-key", "AAPL", "stock"))

    assert [c[1]["kind"] for c in session.calls] == ["mentions", "index"]
    for url, params, headers in session.calls:
        assert url == "https://api.assetfeed.com/api/v2/get_chart_data"
        assert params["class"] == "stock"
        assert params["identifier"] == "AAPL"
        assert params["days"] == 7
        assert headers["Authorization"] == "Bearer test-key"


def test_reading_takes_latest_day_that_arrived():
    reading = asyncio.run(scraper.fetch_reading(FakeSession(), "k", "AAPL", "stock"))

    assert reading == {
        "mention_count": "52", "mention_date": DAYS[-1],
        "index_value": "66", "index_date": DAYS[-1],
    }


def test_null_index_day_is_skipped_not_zero():
    session = FakeSession({("AAPL", "index"): (200, reply([44, 51, 58, None, 49, 62, None]))})
    reading = asyncio.run(scraper.fetch_reading(session, "k", "AAPL", "stock"))

    assert (reading["index_value"], reading["index_date"]) == ("62", DAYS[-2])
    assert reading["mention_date"] == DAYS[-1]


def test_all_null_index_leaves_it_empty():
    session = FakeSession({("AAPL", "index"): (200, reply([None] * 7))})
    reading = asyncio.run(scraper.fetch_reading(session, "k", "AAPL", "stock"))

    assert (reading["index_value"], reading["index_date"]) == ("", "")
    assert reading["mention_count"] == "52"


def test_real_zero_is_kept():
    session = FakeSession({("AAPL", "index"): (200, reply([44, 51, 58, 47, 49, 62, 0]))})
    reading = asyncio.run(scraper.fetch_reading(session, "k", "AAPL", "stock"))

    assert reading["index_value"] == "0"


def test_unknown_asset_gives_empty_reading():
    session = FakeSession({("ZZZZ", "mentions"): (422, {}), ("ZZZZ", "index"): (422, {})})

    assert asyncio.run(scraper.fetch_reading(session, "k", "ZZZZ", "stock")) == {}


# ── feeder agent ─────────────────────────────────────────────────────────────

def test_without_key_nothing_is_requested(monkeypatch):
    session = FakeSession()
    agent = make_agent(monkeypatch, session)
    monkeypatch.delenv("ASSETFEED_API_KEY")
    asyncio.run(agent.scrape())

    assert session.calls == [] and agent.redis.ticks == []


def test_publishes_tick_and_calls_api_once_a_day(monkeypatch):
    session = FakeSession()
    agent = make_agent(monkeypatch, session, tickers="aapl, SPY:etf")
    asyncio.run(agent.scrape())
    asyncio.run(agent.scrape())

    assert len(session.calls) == 4
    assert [c[1]["class"] for c in session.calls] == ["stock", "stock", "etf", "etf"]
    assert [t["ticker"] for t in agent.redis.ticks] == ["AAPL", "SPY", "AAPL", "SPY"]
    assert agent.redis.ticks[0]["source"] == "assetfeed"
    assert agent.redis.ticks[0]["mention_count"] == "52"


def test_ticker_limit_per_day(monkeypatch):
    session = FakeSession()
    agent = make_agent(monkeypatch, session, tickers="AAPL,MSFT,NVDA",
                       ASSETFEED_MAX_TICKERS="2")
    asyncio.run(agent.scrape())

    assert [t["ticker"] for t in agent.redis.ticks] == ["AAPL", "MSFT"]
    assert len(session.calls) == 4


def test_tickers_default_to_positions_then_screener(monkeypatch):
    agent = make_agent(monkeypatch, FakeSession(), tickers="")
    agent.redis.values["broker:position_tickers"] = json.dumps(["TSLA"])
    agent.redis.hashes["scanner:ovtlyr:latest"] = {"NVDA": "{}", "AMD": "{}", "TSLA": "{}"}
    asyncio.run(agent.scrape())

    assert [t["ticker"] for t in agent.redis.ticks] == ["TSLA", "AMD", "NVDA"]


def test_refused_call_pauses_further_requests(monkeypatch):
    session = FakeSession({("AAPL", "mentions"): (429, {})})
    agent = make_agent(monkeypatch, session, tickers="AAPL,MSFT")
    asyncio.run(agent.scrape())
    asyncio.run(agent.scrape())

    assert len(session.calls) == 1
    assert agent.redis.ticks == []


# ── aggregator ───────────────────────────────────────────────────────────────

def test_summary_shows_dated_numbers_without_touching_scores():
    base = build_intelligence("AAPL", {}, {})
    intel = build_intelligence("AAPL", {"assetfeed": {
        "mention_count": "52", "mention_date": DAYS[-1],
        "index_value": "66", "index_date": DAYS[-2],
    }}, {})

    assert intel.summary == (f"AssetFeed: 52 mentions on {DAYS[-1]}, "
                             f"sentiment index 66/100 on {DAYS[-2]}")
    for name in ("sentiment_score", "sentiment_label", "confidence_delta",
                 "actionable", "sources", "social_mentions"):
        assert getattr(intel, name) == getattr(base, name)


def test_summary_omits_missing_index():
    intel = build_intelligence("AAPL", {"assetfeed": {
        "mention_count": "52", "mention_date": DAYS[-1],
        "index_value": "", "index_date": "",
    }}, {})

    assert intel.assetfeed_index is None
    assert intel.summary == f"AssetFeed: 52 mentions on {DAYS[-1]}"


def test_tick_reaches_cached_intel(monkeypatch):
    agent = make_agent(monkeypatch, FakeSession())
    asyncio.run(agent.scrape())

    agg = AggregatorAgent()
    agg.redis = FakeRedis()

    async def nothing(ticker):
        return None

    async def no_fundamentals(ticker):
        return {}

    agg._get_massive_cached = no_fundamentals
    agg._get_uw_flow_cached = agg._get_uw_dp_cached = agg._get_analyst_cached = nothing
    asyncio.run(agg._cache_sentiment(agent.redis.ticks[0]))
    asyncio.run(agg._enrich_candidate({"ticker": "AAPL", "price": "1"}))

    intel = json.loads(agg.redis.values["aggregator:intel:AAPL"])
    assert intel["assetfeed_mentions"] == 52
    assert intel["assetfeed_index"] == 66
    assert intel["sources"] == []
    assert f"AssetFeed: 52 mentions on {DAYS[-1]}" in intel["summary"]
