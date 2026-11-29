"""Tests for reinduct resilience against Exa 429 / Ollama timeouts / typos."""

import pytest

from argos.config import Settings
from argos.db import get_session, init_db
from argos.inductor import reinduct_item
from argos.models import Listing, WatchItem


@pytest.mark.asyncio
async def test_reinduct_preserves_existing_data_when_search_and_llm_fail(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'resilience.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    with get_session() as session:
        item = WatchItem(
            name="McLeod RST Twin Disc Clutch Kit 6913-07",
            raw_request="McLeod reaching 6913-07",
            category="automotive_performance",
            retail_baseline_usd=820.0,
            new_deal_target_usd=740.0,
            used_deal_target_usd=520.0,
            trusted_retailers=[{"name": "Summit Racing", "domain": "summitracing.com"}],
            status="active",
        )
        session.add(item)
        session.flush()
        session.add(
            Listing(
                watch_item_id=item.id,
                provider="universal_retail",
                external_id="lm1",
                url="https://www.lmperformance.com/1044192/6913-07.html",
                title="McLeod RST Twin Disc Clutch Kit 6913-07",
                price_usd=785.42,
                landed_cost_usd=785.42,
                condition="new",
                state="notified",
            )
        )
        session.flush()
        item_id = item.id

    async def fake_search_empty(*args, **kwargs):
        return []

    async def fake_chat_none(*args, **kwargs):
        return None

    async def fake_cl_empty(*args, **kwargs):
        return []

    monkeypatch.setattr("argos.inductor.search_web", fake_search_empty)
    monkeypatch.setattr("argos.inductor.chat_json", fake_chat_none)
    monkeypatch.setattr("argos.inductor._probe_craigslist_sample", fake_cl_empty)

    res = await reinduct_item(item_id, settings)
    assert res is not None
    assert res["skipped"] is True
    assert res["retail_baseline_usd"] == 820.0
    assert res["trusted_retailers_count"] == 1

    with get_session() as session:
        refreshed = session.get(WatchItem, item_id)
        assert refreshed.name == "McLeod RST Twin Disc Clutch Kit 6913-07"
        assert refreshed.category == "automotive_performance"
        assert refreshed.retail_baseline_usd == 820.0
        assert len(refreshed.trusted_retailers) == 1
