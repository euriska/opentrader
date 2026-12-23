"""
AssetFeed reader
Daily mention counts and a 0-100 sentiment index per ticker from the
AssetFeed Market Data API (https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=opentrader).
Needs ASSETFEED_API_KEY.
"""
import aiohttp

API_URL = "https://api.assetfeed.com/api/v2/get_chart_data"
DAYS = 7
NO_DATA_STATUSES = (400, 404, 422)


class AssetFeedError(Exception):
    def __init__(self, status: int):
        super().__init__(f"AssetFeed returned HTTP {status}")
        self.status = status


def open_session():
    return aiohttp.ClientSession()


async def fetch_series(session, api_key: str, ticker: str, asset_class: str, kind: str) -> list:
    """One daily series. Empty when AssetFeed has nothing for this ticker."""
    async with session.get(
        API_URL,
        params={"class": asset_class, "identifier": ticker, "kind": kind, "days": DAYS},
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=aiohttp.ClientTimeout(total=20),
    ) as resp:
        if resp.status in NO_DATA_STATUSES:
            return []
        if resp.status != 200:
            raise AssetFeedError(resp.status)
        body = await resp.json()
    return body.get("data", {}).get("series") or []


def latest_value(series: list):
    """(value, date) of the newest day that has a value. null days are skipped."""
    days = [d for d in series if d.get("value") is not None]
    if not days:
        return None
    day = max(days, key=lambda d: d["date"])
    return day["value"], day["date"]


async def fetch_reading(session, api_key: str, ticker: str, asset_class: str) -> dict:
    """Latest mentions and index for a ticker, as stream fields. {} if neither exists."""
    mentions = latest_value(await fetch_series(session, api_key, ticker, asset_class, "mentions"))
    index = latest_value(await fetch_series(session, api_key, ticker, asset_class, "index"))
    if not mentions and not index:
        return {}
    return {
        "mention_count": str(mentions[0]) if mentions else "",
        "mention_date":  mentions[1] if mentions else "",
        "index_value":   str(index[0]) if index else "",
        "index_date":    index[1] if index else "",
    }
