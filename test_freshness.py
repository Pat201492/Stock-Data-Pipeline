"""Stale cache refresh, dividend yield scale, and the news fallback. No network."""
import json
from datetime import datetime, timedelta, timezone

import pytest

import config
import data_utils
import yf_client


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(data_utils.time, "sleep", lambda s: None)
    monkeypatch.setattr(yf_client, "backoff", lambda context="": None)
    monkeypatch.setattr(config, "YF_RETRIES", 0)
    monkeypatch.delenv("YF_RETRIES", raising=False)


def _stamp(path, **ages_h):
    now = datetime.now(timezone.utc)
    json.dump({t: (now - timedelta(hours=h)).isoformat() for t, h in ages_h.items()},
              open(f"{path}.fetched.json", "w"))


def test_old_entries_are_refetched_fresh_ones_kept(quiet, tmp_path):
    path = str(tmp_path / "c.json")
    cache = {"OLD": {"price": 235}, "NEW": {"price": 10}, "NOSTAMP": {"price": 1}}
    _stamp(path, OLD=30, NEW=1)
    asked = []

    def fetch(batch):
        asked.extend(batch)
        return {t: {"price": 141} for t in batch}, []

    data_utils.run_batches(["OLD", "NEW", "NOSTAMP", "MISSING"], fetch, cache, path,
                           max_age_hours=12)
    assert sorted(asked) == ["MISSING", "NOSTAMP", "OLD"]
    assert cache["OLD"]["price"] == 141 and cache["NEW"]["price"] == 10
    stamps = data_utils.load_stamps(path)
    assert set(stamps) >= {"OLD", "NOSTAMP", "MISSING"}
    assert not data_utils.is_older_than(stamps["OLD"], 12)


def test_failed_refetch_keeps_old_entry(quiet, tmp_path):
    path = str(tmp_path / "c.json")
    cache = {"OLD": {"price": 235}}
    _stamp(path, OLD=30)
    data_utils.run_batches(["OLD"], lambda b: ({}, list(b)), cache, path, max_age_hours=12)
    assert cache["OLD"] == {"price": 235}


def test_without_max_age_cached_entries_are_not_refetched(quiet, tmp_path):
    path = str(tmp_path / "c.json")
    cache = {"OLD": {"price": 235}}
    _stamp(path, OLD=9999)
    asked = []
    data_utils.run_batches(["OLD"], lambda b: (asked.extend(b), ({}, []))[1], cache, path)
    assert asked == []


def test_is_older_than_handles_naive_and_bad_stamps():
    naive = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(tzinfo=None).isoformat()
    assert not data_utils.is_older_than(naive, 3)
    assert data_utils.is_older_than(naive, 1)
    assert data_utils.is_older_than("garbage", 1) and data_utils.is_older_than(None, 1)


def test_div_yield_is_percent_not_percent_times_100():
    from fundamentals import div_yield_pct
    # what Yahoo returns now: dividendYield already in percent, trailing as a fraction
    assert div_yield_pct({"dividendYield": 5.84, "trailingAnnualDividendYield": 0.058}) == 5.84
    assert div_yield_pct({"dividendRate": 2.83}, price=50.11) == pytest.approx(5.647, abs=0.01)
    assert div_yield_pct({"trailingAnnualDividendYield": 0.0226}) == pytest.approx(2.26)
    assert div_yield_pct({}) == 0.0


def test_news_falls_back_to_search_when_ticker_news_fails(monkeypatch):
    import sys
    import types
    import news

    class Broken:
        @property
        def news(self):
            raise RuntimeError("*** YAHOO! FINANCE IS CURRENTLY DOWN! ***")

    monkeypatch.setattr(news, "yf_ticker", lambda t: Broken())
    monkeypatch.setattr(news, "pace", lambda: None)
    fake = types.SimpleNamespace(Search=lambda q, news_count, max_results: types.SimpleNamespace(
        news=[{"title": f"{q} story {i}", "link": f"https://x/{i}", "publisher": "Motley Fool",
               "providerPublishTime": 1797858062} for i in range(news_count + 3)]))
    monkeypatch.setitem(sys.modules, "yfinance", fake)
    arts = news.fetch_articles("NVDA", limit=4)
    assert len(arts) == 4 and arts[0]["title"] == "NVDA story 0"
