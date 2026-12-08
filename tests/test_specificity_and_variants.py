"""Offline unit tests for strict specificity gate, variant_specs scoring, and pinned wishlist URLs."""

import pytest
from fastapi.testclient import TestClient

from argos.api import create_app
from argos.config import Settings
from argos.db import configure_db, get_session, init_db
from argos.models import PriceBenchmark, User, WatchItem
from argos.providers.base import RawListing
from argos.scoring import evaluate_listing, matches_variant_specs
from argos.specificity import validate_watch_specificity
from argos.wishlist_edge import build_public_wishlist_snapshot


@pytest.mark.parametrize(
    "query",
    [
        "cheap tv",
        "budget laptop",
        "good winter jacket",
        "cheap 65 inch 4k oled tv",
        "used sony tv",
        "nike shoes under $100",
        "tv",
        "affordable wireless gaming headphones",
    ],
)
def test_specificity_rejects_broad_queries(query: str) -> None:
    ok, reason = validate_watch_specificity(query)
    assert not ok, f"Expected broad query {query!r} to be rejected"
    assert "Too broad" in reason


@pytest.mark.parametrize(
    "query,url",
    [
        ('LG C4 65" OLED', ""),
        ("Arc'teryx LEAF Atom LT Hoody", ""),
        ("Holley Sniper 2 EFI Master Kit", ""),
        ("Sony WH-1000XM5", ""),
        ("RTX 4090", ""),
        ("PS5", ""),
        ("cheap tv", "https://www.bestbuy.com/site/lg-c4-65/12345.p"),
        ("https://leaf.arcteryx.com/us/en/shop/mens/atom-hoody-lt-gen-2-1", ""),
    ],
)
def test_specificity_accepts_concrete_products_and_urls(query: str, url: str) -> None:
    ok, reason = validate_watch_specificity(query, watch_url=url)
    assert ok, f"Expected concrete query {query!r} (url={url!r}) to pass, got: {reason}"


def test_variant_specs_enforces_edition_gender_size_color() -> None:
    specs = {
        "must_include": ["LEAF|PRO"],
        "must_exclude": ["Commercial", "SL"],
        "gender": "mens",
        "size": "Large",
        "colors": ["Crocodile", "Black"],
    }
    ok, _ = matches_variant_specs(
        "Arc'teryx LEAF Atom LT Hoody Gen 2.1 Men's Large Crocodile", specs
    )
    assert ok

    ok_pro, _ = matches_variant_specs(
        "Arcteryx PRO Atom LT Hoody Mens L Black", specs
    )
    assert ok_pro

    # Rejects commercial / missing LEAF|PRO
    ok_comm, r_comm = matches_variant_specs(
        "Arc'teryx Atom LT Hoody Men's Large Black", specs
    )
    assert not ok_comm and r_comm == "variant_missing_required"

    # Rejects excluded trim
    ok_sl, r_sl = matches_variant_specs(
        "Arc'teryx LEAF Atom SL Hoody Men's Large Black", specs
    )
    assert not ok_sl and r_sl.startswith("variant_excluded:")

    # Rejects opposite gender
    ok_g, r_g = matches_variant_specs(
        "Arc'teryx LEAF Atom LT Hoody Women's Large Black", specs
    )
    assert not ok_g and r_g == "variant_gender_mismatch:womens"

    # Rejects conflicting size
    ok_s, r_s = matches_variant_specs(
        "Arc'teryx LEAF Atom LT Hoody Men's Small Black", specs
    )
    assert not ok_s and r_s == "variant_size_mismatch:s"

    # Rejects conflicting color
    ok_c, r_c = matches_variant_specs(
        "Arc'teryx LEAF Atom LT Hoody Men's Large Blue", specs
    )
    assert not ok_c and r_c == "variant_color_mismatch:blue"


def test_evaluate_listing_rejects_variant_mismatch() -> None:
    settings = Settings(database_url="sqlite:///:memory:", argos_require_auth=False)
    item = WatchItem(
        name="Arc'teryx LEAF Atom LT Hoody",
        raw_request="Arc'teryx LEAF Atom LT Hoody",
        category="apparel",
        required_tokens=["atom"],
        negative_keywords=[],
        retail_baseline_usd=350.0,
        new_deal_target_usd=300.0,
        used_deal_target_usd=220.0,
        variant_specs={
            "must_include": ["LEAF|PRO"],
            "gender": "mens",
            "size": "L",
            "colors": ["Crocodile", "Black"],
        },
    )
    commercial = RawListing(
        provider="universal_retail",
        external_id="comm-1",
        title="Arc'teryx Atom Hoody Men's Large Black",
        url="https://arcteryx.com/us/en/shop/mens/atom-hoody",
        price_usd=260.0,
        market_type="retail",
        condition="new",
    )
    res_comm = evaluate_listing(commercial, item, settings)
    assert not res_comm.passed
    assert res_comm.reason == "variant_missing_required"

    leaf_match = RawListing(
        provider="universal_retail",
        external_id="leaf-1",
        title="Arc'teryx LEAF Atom LT Hoody Gen 2.1 Men's Large Crocodile",
        url="https://us-elitegear.com/products/arcteryx-leaf-atom-lt-hoody",
        price_usd=280.0,
        market_type="retail",
        condition="new",
    )
    res_leaf = evaluate_listing(leaf_match, item, settings)
    assert res_leaf.passed


def test_wishlist_snapshot_pins_url_and_filters_commercial_benchmarks() -> None:
    configure_db("sqlite:///:memory:")
    init_db()
    with get_session() as session:
        user = User(
            username="tester",
            display_name="Tester",
            password_hash="x",
            api_token="t1",
            public_wishlist_token="tok123",
            public_wishlist_allow_claim=True,
        )
        session.add(user)
        session.flush()

        item = WatchItem(
            user_id=user.id,
            name="Arc'teryx LEAF Atom LT Hoody",
            raw_request="Arc'teryx LEAF Atom LT Hoody",
            category="apparel",
            retail_baseline_usd=359.0,
            new_deal_target_usd=300.0,
            is_wishlisted=True,
            wishlist_visibility="all_users",
            wishlist_notes="LEAF/PRO Gen 2.1 only, Men's Large, Crocodile or Black",
            pinned_url="https://us-elitegear.com/products/arcteryx-leaf-atom-lt-hoody-gen-2-1",
            variant_specs={
                "must_include": ["LEAF|PRO"],
                "gender": "mens",
                "size": "L",
                "colors": ["Crocodile", "Black"],
            },
        )
        session.add(item)
        session.flush()

        # Commercial benchmark on arcteryx.com that must NOT appear in wishlist options
        session.add(
            PriceBenchmark(
                watch_item_id=item.id,
                source="arcteryx.com",
                market_type="new",
                price_usd=300.0,
                url="https://arcteryx.com/us/en/shop/mens/atom-hoody",
                title="Arc'teryx Atom Hoody Men's",
            )
        )
        session.flush()

        snap = build_public_wishlist_snapshot(session, user)
        assert len(snap["items"]) == 1
        out = snap["items"][0]
        assert out["buy_url"] == "https://us-elitegear.com/products/arcteryx-leaf-atom-lt-hoody-gen-2-1"
        assert out["pinned_url"] == "https://us-elitegear.com/products/arcteryx-leaf-atom-lt-hoody-gen-2-1"
        assert out["variant_specs"]["size"] == "L"
        # Commercial benchmark should have been filtered out
        urls = [opt["url"] for opt in out["retailer_options"]]
        assert "https://arcteryx.com/us/en/shop/mens/atom-hoody" not in urls


def test_api_induct_rejects_broad_query_with_422() -> None:
    settings = Settings(
        database_url="sqlite:///:memory:",
        argos_require_auth=False,
        argos_api_key="",
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        resp = client.post(
            "/api/items/induct",
            json={"raw_request": "cheap tv", "fetch_image": False},
        )
        assert resp.status_code == 422
        assert "Too broad" in resp.json()["detail"]
