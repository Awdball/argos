"""Tests for product-detail retailer feedback, remove-retailer, and watch deletion."""

from fastapi.testclient import TestClient

from argos.api import create_app
from argos.config import Settings
from argos.db import get_session, init_db
from argos.models import Listing, WatchItem


def test_retailer_feedback_and_listing_id_in_matrix(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'mobile_controls.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    with get_session() as session:
        item = WatchItem(
            name="CyberPower 1500VA",
            raw_request="CyberPower 1500VA",
            trusted_retailers=[
                {"name": "Home Depot", "domain": "homedepot.com", "uncommon": False},
                {"name": "Ace Hardware", "domain": "acehardware.com", "uncommon": False},
            ],
            new_deal_target_usd=180.0,
            status="active",
        )
        session.add(item)
        session.flush()
        listing = Listing(
            watch_item_id=item.id,
            provider="homedepot",
            external_id="hd-1",
            url="https://www.homedepot.com/p/cyber/1",
            title="CyberPower 1500VA",
            price_usd=25.0,
            shipping_usd=0.0,
            landed_cost_usd=25.0,
            condition="new",
            location_text="Home Depot",
            state="notified",
        )
        session.add(listing)
        session.flush()
        item_id = item.id
        listing_id = listing.id

    client = TestClient(create_app(settings))
    dash = client.get("/api/dashboard").json()
    matrix = dash["items"][0]["retailer_matrix"]
    hd_row = next(r for r in matrix if r["domain"] == "homedepot.com")
    assert hd_row["listing_id"] == listing_id

    # Report scrape issue on retailer without listing_id
    r_gap = client.post(
        f"/api/items/{item_id}/retailer-feedback",
        json={"domain": "acehardware.com", "action": "scrape_issue", "notes": "Not carried"},
    )
    assert r_gap.status_code == 200
    assert r_gap.json()["provider_gap_domain"] == "acehardware.com"

    # Drop acehardware.com from watch item's trusted_retailers
    r_rem = client.post(
        f"/api/items/{item_id}/retailer-feedback",
        json={"domain": "acehardware.com", "action": "remove"},
    )
    assert r_rem.status_code == 200
    assert r_rem.json()["trusted_retailers_count"] == 1

    # Delete watch item
    r_del = client.delete(f"/api/items/{item_id}")
    assert r_del.status_code == 200
    assert client.get("/api/items").json() == []


def test_retailer_feedback_expired_prunes_benchmarks_and_listings(tmp_path):
    from argos.models import PriceBenchmark

    db_url = f"sqlite:///{tmp_path / 'retail_expired.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    with get_session() as session:
        item = WatchItem(
            name="64GB DDR4 RAM Kit",
            raw_request="64GB DDR4 RAM Kit",
            trusted_retailers=[
                {"name": "Micro Center", "domain": "microcenter.com", "uncommon": False},
            ],
            retail_baseline_usd=460.0,
            new_deal_target_usd=380.0,
            status="active",
        )
        session.add(item)
        session.flush()
        session.add(
            PriceBenchmark(
                watch_item_id=item.id,
                source="microcenter.com",
                market_type="new",
                price_usd=344.99,
                url="https://www.microcenter.com/product/618859/dead-kit",
                title="Crucial Ballistix 64GB",
            )
        )
        session.add(
            Listing(
                watch_item_id=item.id,
                provider="microcenter_retail",
                external_id="mc-dead-2",
                url="https://www.microcenter.com/product/632930/dead-kit-2",
                title="TeamGroup 64GB",
                price_usd=229.99,
                landed_cost_usd=229.99,
                condition="new",
                state="notified",
            )
        )
        session.flush()
        item_id = item.id

    client = TestClient(create_app(settings))
    r_exp = client.post(
        f"/api/items/{item_id}/retailer-feedback",
        json={"domain": "microcenter.com", "action": "expired"},
    )
    assert r_exp.status_code == 200
    data = r_exp.json()
    assert data["status"] == "expired"
    assert data["deleted_benchmarks"] == 1
    assert data["expired_listings"] == 1

    dash = client.get("/api/dashboard").json()
    mc_row = next(r for r in dash["items"][0]["retailer_matrix"] if r["domain"] == "microcenter.com")
    assert mc_row["price_usd"] is None
    assert mc_row["listing_id"] is None
