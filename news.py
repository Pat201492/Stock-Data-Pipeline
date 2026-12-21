"""
news.py — Fetch news and sentiment for stocks in the database
"""
import math, time, warnings
from datetime import datetime

import config
warnings.filterwarnings("ignore")

from yf_client import yf_ticker, pace, is_empty, EmptyUpstreamResponse, tolerate_empties
from data_utils import sf
from database import SessionLocal, News, Stock, PriceHistory, init_db

try:
    from textblob import TextBlob
    HAS_TEXTBLOB = True
except ImportError:
    HAS_TEXTBLOB = False


def sentiment_score(text):
    if not HAS_TEXTBLOB or not text:
        return 0.0
    try:
        return round(TextBlob(text).sentiment.polarity, 3)
    except Exception:
        return 0.0


def fetch_articles(ticker, limit=10):
    """Recent articles for a ticker. Ticker.news has been failing ("YAHOO! FINANCE IS
    CURRENTLY DOWN") while Yahoo's search endpoint still serves news, so that's the
    fallback. Both shapes (nested "content" and flat) are parsed below."""
    try:
        articles = yf_ticker(ticker).news or []
    except Exception:
        articles = []
    if not articles:
        try:
            import yfinance as yf
            pace()
            articles = yf.Search(ticker, news_count=limit, max_results=0).news or []
        except Exception:
            articles = []
    return articles[:limit]


def fetch_and_store_news(ticker, db, limit=10):
    articles = fetch_articles(ticker, limit)
    if not articles:
        return 0

    saved = 0
    for art in articles:
        # yfinance >=0.2.x nests fields under "content"; fall back to legacy flat schema.
        c = art.get("content", art)

        title = c.get("title", "")
        url = (
            (c.get("canonicalUrl") or {}).get("url")
            or (c.get("clickThroughUrl") or {}).get("url")
            or c.get("link") or c.get("url", "")
        )
        if not title or not url:
            continue

        summary = c.get("summary") or c.get("description") or ""

        existing = db.query(News).filter(News.ticker == ticker, News.url == url).first()
        if existing:
            # Backfill summary on rows ingested before the column existed.
            if summary and not existing.summary:
                existing.summary = summary
                saved += 1
            continue

        # New schema: ISO8601 string in pubDate/displayTime. Legacy: epoch in providerPublishTime.
        ts = art.get("providerPublishTime")
        iso = c.get("pubDate") or c.get("displayTime")
        if ts:
            dt = datetime.fromtimestamp(ts)
        elif iso:
            try:
                dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
            except ValueError:
                dt = datetime.utcnow()
        else:
            dt = datetime.utcnow()

        publisher = (c.get("provider") or {}).get("displayName", "") or art.get("publisher", "")

        db.add(News(
            ticker=ticker,
            title=title,
            url=url,
            publisher=publisher,
            published_at=dt,
            sentiment=sentiment_score(title),
            summary=summary,
        ))
        saved += 1

    try:
        db.commit()
    except Exception:
        db.rollback()
    return saved


def fetch_and_store_prices(ticker, db, period="1y"):
    """Fetch price history and store, raising EmptyUpstreamResponse if empty."""
    try:
        t    = yf_ticker(ticker)
        hist = t.history(period=period)
        if hist.empty:
            raise EmptyUpstreamResponse(f"empty price history for {ticker}", symbol=ticker, label="history")
    except EmptyUpstreamResponse:
        raise
    except Exception:
        raise EmptyUpstreamResponse(f"price history fetch failed for {ticker}", symbol=ticker, label="history")

    saved = 0
    for date, row in hist.iterrows():
        date_str = date.strftime("%Y-%m-%d")
        # Guard against NaN values (issue #39): reject NaN close prices
        close_val = sf(row.get("Close"))
        if close_val is None:
            continue
        vol_val = sf(row.get("Volume", 0)) or 0.0

        existing = (
            db.query(PriceHistory)
            .filter(PriceHistory.ticker == ticker, PriceHistory.date == date_str)
            .first()
        )
        if existing:
            continue
        db.add(PriceHistory(
            ticker=ticker,
            date=date_str,
            close=round(close_val, 4),
            volume=vol_val,
        ))
        saved += 1

    try:
        db.commit()
    except Exception:
        db.rollback()
    return saved


NEWS_STALE_HOURS  = 24
PRICE_STALE_HOURS = 6


def _tickers_needing_news(tickers, db):
    """Return tickers with no news in the past NEWS_STALE_HOURS hours."""
    from sqlalchemy import func
    from datetime import timedelta, datetime as _dt
    cutoff = _dt.utcnow() - timedelta(hours=NEWS_STALE_HOURS)
    recent = {
        r.ticker for r in
        db.query(News.ticker)
        .filter(News.ticker.in_(tickers), News.last_updated >= cutoff)
        .distinct().all()
    }
    return [t for t in tickers if t not in recent]


def _tickers_needing_prices(tickers, db):
    """Return tickers with no price row today."""
    from datetime import datetime as _dt
    today = _dt.utcnow().strftime("%Y-%m-%d")
    have = {
        r.ticker for r in
        db.query(PriceHistory.ticker)
        .filter(PriceHistory.ticker.in_(tickers), PriceHistory.date == today)
        .all()
    }
    return [t for t in tickers if t not in have]


def main(tickers=None, limit_per_ticker=10):
    init_db()
    db = SessionLocal()

    explicit = tickers is not None
    if tickers is None:
        rows = db.query(Stock.ticker).order_by(Stock.rank).limit(1500).all()
        tickers = [r.ticker for r in rows]

    need_news   = _tickers_needing_news(tickers, db)
    need_prices = _tickers_needing_prices(tickers, db)
    print(f"News:   {len(need_news)}/{len(tickers)} tickers need update")
    print(f"Prices: {len(need_prices)}/{len(tickers)} tickers need update")

    all_need = sorted(set(need_news) | set(need_prices), key=lambda t: tickers.index(t) if t in tickers else 9999)

    price_empty = 0
    for i, ticker in enumerate(all_need):
        if i % 50 == 0:
            print(f"  {i}/{len(all_need)}")
        if ticker in need_news:
            fetch_and_store_news(ticker, db, limit=limit_per_ticker)
        if ticker in need_prices:
            try:
                fetch_and_store_prices(ticker, db)
            except EmptyUpstreamResponse:
                price_empty += 1
        time.sleep(0.3)

    # Index ETF proxies (#65): prices only -- no news, and never counted as
    # universe tickers. Skipped when an explicit ticker list was passed.
    proxies = [] if explicit else _tickers_needing_prices(
        [t for t in config.INDEX_PROXIES if t not in tickers], db)
    for ticker in proxies:
        try:
            fetch_and_store_prices(ticker, db)
        except EmptyUpstreamResponse:
            print(f"  index proxy {ticker}: empty price history")
        time.sleep(0.3)

    db.close()
    # Report empty-response rate for price fetches (issue #39)
    if need_prices:
        tolerate_empties("news:prices", len(need_prices), price_empty, max_empty_rate=0.25)
    print(f"Done — updated {len(all_need)} tickers.")


if __name__ == "__main__":
    main()
