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
