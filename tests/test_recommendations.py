"""Tests for API key guard, reinduct, snippet alert suppression, promo math, and digest."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from argos.api import create_app
from argos.config import Settings
from argos.db import get_session, init_db
from argos.models import PriceBenchmark, WatchItem, utcnow
from argos.providers.base import RawListing
from argos.scheduler import build_close_to_target_digest, ingest_external_listing
from argos.scoring import evaluate_listing


def test_api_key_guard_protects_mutating_routes_only(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'auth.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False, argos_api_key="secret-123")
    client = TestClient(create_app(settings))

    assert client.get("/api/health").status_code == 200
    assert client.get("/api/items").status_code == 200

    # Unauthenticated POST fails with 401
    r_unauth = client.post("/api/items/induct", json={"raw_request": "Holley 750"})
    assert r_unauth.status_code == 401

    # Valid Bearer token succeeds
    r_auth = client.post(
        "/api/items/induct",
        headers={"Authorization": "Bearer secret-123"},
        json={
            "raw_request": "Holley 750",
            "fetch_image": False,
            "override_payload": {"name": "Holley 750", "category": "automotive_performance"},
        },
    )
    assert r_auth.status_code == 200


def test_promo_code_discount_applied_in_evaluate_listing():
    settings = Settings(database_url="sqlite:///:memory:", enable_telegram=False)
    item = WatchItem(
        id=1,
        name="Holley 750 4150",
        raw_request="Holley 750 4150",
        required_tokens=["holley", "750"],
        new_deal_target_usd=410.0,
        trusted_retailers=[
            {"name": "Summit Racing", "domain": "summitracing.com", "promo_pct": 15, "coupon_code": "SUMMIT15"}
        ],
    )
    # $460 list price -> 15% off = $391.00 <= $410 target!
    raw = RawListing(
        provider="universal_retail",
        external_id="sr1",
        url="https://www.summitracing.com/parts/hly-0-4779s",
        title="Holley 750 4150 Double Pumper",
        price_usd=460.0,
        market_type="retail",
    )
    ev = evaluate_listing(raw, item, settings)
    assert ev.passed is True
    assert ev.landed_cost_usd == 391.0
    assert "SUMMIT15" in ev.reason


@pytest.mark.asyncio
async def test_unverified_snippet_listing_suppresses_telegram_alert(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'snippet_gate.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    with get_session() as session:
        item = WatchItem(
            name="CyberPower 1500VA",
            raw_request="CyberPower 1500VA",
            required_tokens=["cyberpower"],
            new_deal_target_usd=180.0,
            status="active",
        )
        session.add(item)
        session.flush()
        item_id = item.id

    alerts_fired = []

    async def fake_alert(listing_id: int, reason: str):
        alerts_fired.append((listing_id, reason))

    raw = RawListing(
        provider="universal_retail",
        external_id="snip-1",
        url="https://www.homedepot.com/p/cyberpower/1",
        title="CyberPower 1500VA UPS",
        price_usd=150.0,
        market_type="retail",
        is_verified=False,
    )
    res = await ingest_external_listing(raw, settings, watch_item_id=item_id, alert_cb=fake_alert)
    assert res["results"][0]["will_notify"] is False
    assert alerts_fired == []


def test_close_to_target_digest_and_reinduct_endpoint(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'digest.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    with get_session() as session:
        item = WatchItem(
            name="Holley 750",
            raw_request="Holley 750",
            new_deal_target_usd=400.0,
            status="active",
        )
        session.add(item)
        session.flush()
        session.add(
            PriceBenchmark(
                watch_item_id=item.id,
                source="msrp_induction",
                market_type="new",
                price_usd=430.0,  # +7.5% above $400 target
                observed_at=utcnow() - timedelta(days=5),
            )
        )
        session.flush()
        digest = build_close_to_target_digest(session)
        assert len(digest) == 1
        assert digest[0]["gap_pct"] == 7.5
        item_id = item.id

    async def fake_reinduct(iid, cfg):
        with get_session() as session:
            it = session.get(WatchItem, iid)
            it.category = "automotive_performance"
            it.retail_baseline_usd = 500.0
        return {"id": iid, "category": "automotive_performance", "retail_baseline_usd": 500.0}

    monkeypatch.setattr("argos.api.reinduct_item", fake_reinduct)
    client = TestClient(create_app(settings))
    assert client.get("/api/digest").json()["close_to_target"][0]["watch_item_id"] == item_id
    r = client.post(f"/api/items/{item_id}/reinduct")
    assert r.status_code == 200
    assert r.json()["category"] == "automotive_performance"
