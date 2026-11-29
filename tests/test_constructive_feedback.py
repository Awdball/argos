"""Tests for constructive feedback loops (wrong_item, expired OOS, distance, price, bought)."""

from argos.config import Settings
from argos.db import get_session, init_db
from argos.models import FeedbackEvent, Listing, PriceBenchmark, ProviderGap, WatchItem
from argos.scheduler import apply_listing_feedback


def test_constructive_feedback_loops(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'constructive.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    with get_session() as session:
        item = WatchItem(
            name="DeWitts 32-4138006M Radiator & Fan",
            raw_request="DeWitts 32-4138006M",
            negative_keywords=["manual"],
            new_deal_target_usd=950.0,
            used_deal_target_usd=600.0,
            radius_miles=60,
            status="active",
        )
        session.add(item)
        session.flush()

        # 1. Wrong Item with keyword learns negative_keywords
        l_wrong = Listing(
            watch_item_id=item.id,
            provider="universal_retail",
            external_id="w1",
            url="https://www.speedwaymotors.com/p/1",
            title="DeWitts Radiator Only",
            price_usd=529.99,
            landed_cost_usd=529.99,
            condition="new",
            location_text="Speedway Motors",
            state="notified",
        )
        # 2. Repeated OOS (>= 2) on same retail domain opens ProviderGap
        l_oos1 = Listing(
            watch_item_id=item.id,
            provider="universal_retail",
            external_id="o1",
            url="https://www.holley.com/p/1",
            title="Holley Part 1",
            price_usd=700.0,
            landed_cost_usd=700.0,
            condition="new",
            location_text="Holley",
            state="notified",
        )
        l_oos2 = Listing(
            watch_item_id=item.id,
            provider="universal_retail",
            external_id="o2",
            url="https://www.holley.com/p/2",
            title="Holley Part 2",
            price_usd=710.0,
            landed_cost_usd=710.0,
            condition="new",
            location_text="Holley",
            state="notified",
        )
        # 3. Distance tightens radius_miles
        l_far = Listing(
            watch_item_id=item.id,
            provider="craigslist",
            external_id="d1",
            url="https://dallas.craigslist.org/1",
            title="Used DeWitts",
            price_usd=500.0,
            landed_cost_usd=500.0,
            condition="used",
            distance_miles=45.0,
            state="notified",
        )
        # 4. Price rejected below target logs calibration hint
        l_price = Listing(
            watch_item_id=item.id,
            provider="universal_retail",
            external_id="p1",
            url="https://www.summitracing.com/p/1",
            title="DeWitts",
            price_usd=900.0,
            landed_cost_usd=900.0,
            condition="new",
            state="notified",
        )
        # 5a. Bought secondhand records market_type="used"
        l_bought_used = Listing(
            watch_item_id=item.id,
            provider="craigslist",
            external_id="b1",
            url="https://dallas.craigslist.org/2",
            title="Used DeWitts",
            price_usd=520.0,
            landed_cost_usd=520.0,
            condition="used",
            state="notified",
        )
        session.add_all([l_wrong, l_oos1, l_oos2, l_far, l_price, l_bought_used])
        session.flush()

        res_wrong = apply_listing_feedback(session, l_wrong.id, "wrong", settings, notes="radiator only, automatic")
        assert res_wrong["added_negative_keywords"] == ["radiator only", "automatic"]
        assert "radiator only" in item.negative_keywords

        res_oos1 = apply_listing_feedback(session, l_oos1.id, "expired", settings)
        assert res_oos1["provider_gap_id"] is None
        res_oos2 = apply_listing_feedback(session, l_oos2.id, "expired", settings)
        assert res_oos2["provider_gap_domain"] == "holley.com"
        assert session.query(ProviderGap).filter_by(domain="holley.com").first() is not None

        res_far = apply_listing_feedback(session, l_far.id, "distance", settings)
        assert res_far["new_radius_miles"] == 40
        assert item.radius_miles == 40

        apply_listing_feedback(session, l_price.id, "price", settings)
        fb_price = session.query(FeedbackEvent).filter_by(listing_id=l_price.id).first()
        assert "target_calibration_hint" in fb_price.notes

        apply_listing_feedback(session, l_bought_used.id, "bought", settings)
        bm = session.query(PriceBenchmark).filter_by(watch_item_id=item.id, source="user_purchased").first()
        assert bm is not None
        assert bm.market_type == "used"
        assert bm.price_usd == 520.0


def test_bought_prefer_not_to_share_skips_benchmark(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'bought_private.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    with get_session() as session:
        item = WatchItem(name="Test", raw_request="Test", status="active")
        session.add(item)
        session.flush()
        lst = Listing(
            watch_item_id=item.id,
            provider="craigslist",
            external_id="priv1",
            url="https://dallas.craigslist.org/priv1",
            title="Test",
            price_usd=300.0,
            landed_cost_usd=300.0,
            condition="used",
            state="notified",
        )
        session.add(lst)
        session.flush()

        res = apply_listing_feedback(session, lst.id, "bought", settings, notes="prefer not to share")
        assert res["watch_status"] == "archived"
        assert session.query(PriceBenchmark).filter_by(watch_item_id=item.id).count() == 0
