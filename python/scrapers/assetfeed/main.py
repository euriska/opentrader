"""AssetFeed Scraper Agent"""
import asyncio
import json
import os
from datetime import datetime, timezone
import structlog

from scrapers.base import BaseScraper
from . import scraper

log = structlog.get_logger("scraper-assetfeed")

MAX_TICKERS = 5            # new tickers looked up per UTC day
CACHE_TTL   = 2 * 86400
PAUSE_KEY   = "assetfeed:pause"


class AssetFeedScraperAgent(BaseScraper):
    SOURCE      = "assetfeed"
    TRIGGER_JOB = "scrape_assetfeed"
    GROUP_KEY   = "scraper-assetfeed"

    def __init__(self):
        super().__init__("scraper-assetfeed")

    async def _tickers(self) -> list:
        """(ticker, asset_class) pairs: ASSETFEED_TICKERS, else positions + screener."""
        names = os.getenv("ASSETFEED_TICKERS", "").split(",")
        if not any(n.strip() for n in names):
            names = json.loads(await self.redis.get("broker:position_tickers") or "[]")
            names += sorted(await self.redis.hkeys("scanner:ovtlyr:latest"))

        found = {}
        for name in names:
            ticker, _, asset_class = name.strip().partition(":")
            if ticker:
                found.setdefault(ticker.upper(), asset_class.lower() or "stock")
        return list(found.items())

    async def scrape(self):
        api_key = os.getenv("ASSETFEED_API_KEY", "")
        if not api_key:
            log.debug("scraper-assetfeed.disabled", reason="ASSETFEED_API_KEY not set")
            return

        tickers = await self._tickers()
        limit = int(os.getenv("ASSETFEED_MAX_TICKERS") or MAX_TICKERS)
        # The data is daily, so each ticker is looked up once a day and republished from Redis.
        cache_key = f"assetfeed:day:{datetime.now(timezone.utc).date().isoformat()}"
        cache = await self.redis.hgetall(cache_key)

        missing = [t for t in tickers if t[0] not in cache][:max(limit - len(cache), 0)]
        if missing and not await self.redis.get(PAUSE_KEY):
            await self._fetch(api_key, missing, cache_key, cache)

        published = 0
        for ticker, _ in tickers:
            reading = json.loads(cache.get(ticker) or "{}")
            if reading:
                await self.publish(ticker, reading)
                published += 1

        log.info("scraper-assetfeed.published", count=published)

    async def _fetch(self, api_key: str, tickers: list, cache_key: str, cache: dict):
        try:
            async with scraper.open_session() as session:
                for ticker, asset_class in tickers:
                    reading = await scraper.fetch_reading(session, api_key, ticker, asset_class)
                    cache[ticker] = json.dumps(reading)
                    await self.redis.hset(cache_key, ticker, cache[ticker])
                    await self.redis.expire(cache_key, CACHE_TTL)
        except Exception as e:
            # A refused key or limit will not recover in minutes; a network error might.
            refused = getattr(e, "status", None) in (401, 403, 429)
            await self.redis.set(PAUSE_KEY, "1", ex=6 * 3600 if refused else 900)
            log.warning("scraper-assetfeed.fetch_failed", error=str(e))


async def main():
    agent = AssetFeedScraperAgent()
    try:
        await agent.run()
    finally:
        await agent.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
