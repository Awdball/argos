"""Tests for structured specs, unified listing viability, JobQueue, and GPU-aware AI routing."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

from argos.ai_settings import save_ai_endpoints_config
from argos.companion import build_item_companion_view
from argos.config import Settings
from argos.db import get_session, init_db
from argos.job_queue import (
    claim_next_job,
    complete_job,
    enqueue_job,
    fail_job,
    get_queue_stats,
    queue_for_provider,
    reclaim_stale_jobs,
)
from argos.models import Listing, WatchItem, utcnow
from argos.ollama_client import chat_json
from argos.providers.base import RawListing
from argos.scoring import evaluate_listing
from argos.specs import (
    compute_listing_viability,
    lookup_spec_cache,
    normalize_structured_spec,
    save_spec_cache,
    sync_listing_viability,
)


@pytest.fixture
def temp_db(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'test_rewrite.db'}"
    init_db(db_url)
    return Settings(database_url=db_url)


def test_structured_spec_scoring_and_breakdown(temp_db):
    item = WatchItem(
        name="Holley 4150 Carburetor",
        raw_request="Holley 4150 650cfm carburetor",
        category="automotive",
        retail_baseline_usd=600.0,
        new_deal_target_usd=500.0,
        used_deal_target_usd=350.0,
        structured_spec=normalize_structured_spec(
            {
                "brand": "Holley",
                "must_be_genuine": True,
                "condition_floor": "new",
                "excludes": ["proform", "brawler"],
            },
            name="Holley 4150 Carburetor",
            category="automotive",
        ),
    )

    bad_brand = RawListing(
        provider="ebay",
        external_id="1",
        url="https://ebay.com/itm/1",
        title="650 CFM 4150 Carburetor",
        price_usd=420.0,
        shipping_usd=0.0,
        condition="new",
    )
    ev1 = evaluate_listing(bad_brand, item, temp_db)
    assert not ev1.passed
    assert "non_genuine_or_clone" in ev1.reason

    bad_excl = RawListing(
        provider="ebay",
        external_id="2",
        url="https://ebay.com/itm/2",
        title="Holley Proform 4150 Carburetor",
        price_usd=420.0,
        shipping_usd=0.0,
        condition="new",
    )
    ev2 = evaluate_listing(bad_excl, item, temp_db)
    assert not ev2.passed
    assert "negative_keyword:proform" in ev2.reason

    good = RawListing(
        provider="ebay",
        external_id="3",
        url="https://ebay.com/itm/3",
        title="Genuine Holley 4150 650CFM Carburetor",
        price_usd=420.0,
        shipping_usd=10.0,
        condition="new",
    )
    ev3 = evaluate_listing(good, item, temp_db)
    assert ev3.passed
    assert ev3.score_breakdown["landed_cost_usd"] == 430.0
    assert ev3.score_breakdown["reasons"]


def test_spec_cache_roundtrip(temp_db):
    with get_session() as session:
        item = WatchItem(
            name="Milwaukee M18 Fuel Blower",
            raw_request="Milwaukee M18 Fuel Blower 2724-20",
            category="tools",
            retail_baseline_usd=179.0,
            structured_spec={"brand": "Milwaukee", "kit_geometry": "bare_tool"},
            trusted_retailers=[{"name": "Home Depot", "domain": "homedepot.com"}],
            active_providers=["ebay", "homedepot"],
        )
        session.add(item)
        session.flush()
        save_spec_cache(session, item)

    with get_session() as session:
        hit = lookup_spec_cache(session, "  milwaukee  m18 fuel blower 2724-20 ")
        assert hit is not None
        assert hit.structured_spec["brand"] == "Milwaukee"
        assert hit.hit_count == 2


def test_unified_listing_viability_filters_companion(temp_db):
    with get_session() as session:
        item = WatchItem(
            name="2x32GB DDR4 RAM",
            raw_request="2x32GB DDR4 RAM",
            category="computer_hardware",
            retail_baseline_usd=150.0,
            used_deal_target_usd=110.0,
            active_providers=["ebay"],
        )
        session.add(item)
        session.flush()

        live_lst = Listing(
            watch_item_id=item.id,
            provider="ebay",
            external_id="live1",
            url="https://ebay.com/itm/live1",
            title="Corsair 2x32GB DDR4 3600",
            price_usd=95.0,
            shipping_usd=0.0,
            landed_cost_usd=95.0,
            condition="used",
            deal_score=80.0,
            deal_reason="$95 (14% under $110 target)",
            state="new",
            verification_status="verified_live",
        )
        sync_listing_viability(live_lst)

        dead_lst = Listing(
            watch_item_id=item.id,
            provider="facebook_browser",
            external_id="dead1",
            url="https://facebook.com/marketplace/item/1",
            title="DDR4 RAM",
            price_usd=20.0,
            shipping_usd=0.0,
            landed_cost_usd=20.0,
            condition="used",
            deal_score=0.0,
            deal_reason="below_sane_price_floor:$20.00<$27.00",
            state="ignored",
        )
        sync_listing_viability(dead_lst)
        assert live_lst.is_viable is True
        assert dead_lst.is_viable is False

        session.add_all([live_lst, dead_lst])
        session.flush()
        session.refresh(item)

        view = build_item_companion_view(item, {}, temp_db)
        assert len(view["viable_secondhand_deals"]) == 1
        assert view["viable_secondhand_deals"][0]["external_id"] if "external_id" in view["viable_secondhand_deals"][0] else view["viable_secondhand_deals"][0]["title"] == "Corsair 2x32GB DDR4 3600"
        assert compute_listing_viability(dead_lst) is False


def test_job_queue_lifecycle_and_routing(temp_db):
    assert queue_for_provider("ebay") == "http"
    assert queue_for_provider("facebook_browser") == "browser"
    assert queue_for_provider("costco_browser") == "browser"

    with get_session() as session:
        j1 = enqueue_job(session, queue="http", job_type="scan_provider", watch_item_id=None, provider="ebay", priority=5)
        j1_dup = enqueue_job(session, queue="http", job_type="scan_provider", watch_item_id=None, provider="ebay", priority=2)
        assert j1.id == j1_dup.id
        assert j1.priority == 2

        claimed = claim_next_job(session, ["http"], "worker-http:1")
        assert claimed is not None
        assert claimed.id == j1.id
        assert claimed.status == "running"

        stats = get_queue_stats(session)
        assert stats["http"]["running"] == 1

        fail_job(session, claimed.id, "timeout", retry_delay_seconds=0)
        session.flush()
        assert claimed.status == "pending"

        claimed2 = claim_next_job(session, ["http"], "worker-http:1")
        assert claimed2 is not None
        claimed2.locked_at = utcnow() - timedelta(minutes=20)
        session.flush()
        assert reclaim_stale_jobs(session, stale_minutes=15) == 1

        claimed3 = claim_next_job(session, ["http"], "worker-http:1")
        assert claimed3 is not None
        complete_job(session, claimed3.id)
        assert claimed3.status == "done"


@pytest.mark.asyncio
async def test_gpu_aware_ai_fallback_on_error(temp_db):
    save_ai_endpoints_config(
        {
            "active_endpoint_id": "local-ollama",
            "endpoints": [
                {
                    "id": "local-ollama",
                    "name": "Local Ollama",
                    "base_url": "http://ollama:11434",
                    "model": "qwen3.8:27b",
                    "api_format": "ollama",
                },
                {
                    "id": "google-gemini",
                    "name": "Google Gemini",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                    "model": "gemini-3-flash-preview",
                    "api_format": "openai",
                    "api_key": "test-gemini-key",
                },
            ],
        },
        temp_db,
    )

    calls = []

    async def fake_post(target, sys_p, usr_p, timeout):
        calls.append(target.endpoint_id)
        if target.endpoint_id == "local-ollama":
            raise RuntimeError("GPU OOM")
        return {"ok": True}

    with patch("argos.ollama_client._post_chat_request", new=AsyncMock(side_effect=fake_post)):
        res = await chat_json("sys", "usr", temp_db)
        assert res == {"ok": True}
        assert calls == ["local-ollama", "google-gemini"]

    calls.clear()
    with patch("argos.ollama_client._post_chat_request", new=AsyncMock(side_effect=fake_post)):
        res_long = await chat_json("sys", "x" * 50000, temp_db)
        assert res_long == {"ok": True}
        assert calls == ["google-gemini"]


def test_schema_migrations_add_listing_and_spec_columns(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from argos.db import ensure_schema_migrations

    eng = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE watch_items (id INTEGER PRIMARY KEY, name TEXT)"))
        conn.execute(text("CREATE TABLE listings (id INTEGER PRIMARY KEY, watch_item_id INTEGER)"))
    ensure_schema_migrations(eng)
    insp = inspect(eng)
    wcols = {c["name"] for c in insp.get_columns("watch_items")}
    lcols = {c["name"] for c in insp.get_columns("listings")}
    assert "structured_spec" in wcols
    assert "is_viable" in lcols
    assert "verification_status" in lcols
    assert "score_breakdown" in lcols


def test_compound_model_and_hardware_vs_media_guards(temp_db):
    ps5_pro = WatchItem(
        name="Sony PlayStation 5 Pro",
        raw_request="PS5 Pro",
        category="electronics",
        retail_baseline_usd=699.99,
        new_deal_target_usd=649.0,
        used_deal_target_usd=550.0,
        required_tokens=["ps5|playstation 5", "pro"],
    )
    baseball = RawListing(
        provider="ebay",
        external_id="bb1",
        url="https://ebay.com/itm/bb1",
        title="Professional Baseball Spirits 2026 Pro PS5 sealed region free",
        price_usd=220.0,
        shipping_usd=0.0,
        condition="new",
    )
    ev_bb = evaluate_listing(baseball, ps5_pro, temp_db)
    assert not ev_bb.passed
    assert ev_bb.reason.startswith("missing_compound_model:") or ev_bb.reason.startswith("media_or_game_not_hardware:")

    console_ok = RawListing(
        provider="ebay",
        external_id="ps5p1",
        url="https://ebay.com/itm/ps5p1",
        title="Sony PlayStation 5 Pro 2TB Console - Sealed",
        price_usd=620.0,
        shipping_usd=0.0,
        condition="new",
    )
    ev_ok = evaluate_listing(console_ok, ps5_pro, temp_db)
    assert ev_ok.passed

    game_watch = WatchItem(
        name="Elden Ring PS5 Game",
        raw_request="Elden Ring PS5 Game",
        category="gaming",
        retail_baseline_usd=59.99,
        new_deal_target_usd=35.0,
    )
    game_listing = RawListing(
        provider="ebay",
        external_id="er1",
        url="https://ebay.com/itm/er1",
        title="Elden Ring PS5 Region Free Sealed",
        price_usd=29.0,
        shipping_usd=0.0,
        condition="new",
    )
    ev_game = evaluate_listing(game_listing, game_watch, temp_db)
    assert ev_game.passed


def test_fallback_research_plan_never_invents_300_baseline():
    from argos.inductor import _fallback_research_plan

    plan = _fallback_research_plan("Lego Woodland Mushrooms 11505", [], [], [])
    assert plan["retail_baseline_usd"] is None
    assert plan["new_deal_target_usd"] is None
    assert plan["used_deal_target_usd"] is None


def test_retailer_domain_and_benchmark_outlier_guards():
    from argos.companion import _is_valid_benchmark_price
    from argos.inductor import _merge_default_retailers
    from argos.providers.link_resolver import is_non_retail_source_url

    assert is_non_retail_source_url("https://www.autotrader.com/cars-for-sale/lexus/gs-350/f-sport") is True
    assert is_non_retail_source_url("https://www.cars.com/vehicledetail/123") is True
    assert is_non_retail_source_url("https://www.target.com/p/lego/-/A-123") is False

    assert _is_valid_benchmark_price(32897.0, 199.99) is False
    assert _is_valid_benchmark_price(179.99, 199.99) is True

    merged = _merge_default_retailers([], "general", "LEGO Icons Back to the Future Time Machine 10300")
    domains = {r["domain"] for r in merged}
    assert {"target.com", "walmart.com", "amazon.com", "lego.com"}.issubset(domains)


def test_pc_steam_platform_guard_and_loaded_retailer(temp_db):
    from argos.inductor import _merge_default_retailers
    from argos.providers.registry import select_providers_for_item

    provs = select_providers_for_item("electronics", "Jurassic World Evolution 3: Rebirth Expansion PC - DLC Key For STEAM")
    assert "facebook_browser" not in provs
    assert "craigslist" not in provs
    assert "universal_retail" in provs

    steam_trs = _merge_default_retailers([], "electronics", "Jurassic World Evolution 3: Rebirth Expansion PC - DLC Key For STEAM")
    steam_doms = {r["domain"] for r in steam_trs}
    assert {"loaded.com", "store.steampowered.com", "fanatical.com"}.issubset(steam_doms)

    dlc_watch = WatchItem(
        name="Jurassic World Evolution 3: Rebirth Expansion PC - DLC Key For STEAM",
        raw_request="Jurassic World Evolution 3: Rebirth Expansion PC - DLC Key For STEAM",
        category="pc_gaming",
        retail_baseline_usd=29.99,
        new_deal_target_usd=24.99,
    )
    ps5_ver = RawListing(
        provider="universal_retail",
        external_id="ps5_jwe",
        url="https://bestbuy.com/jwe3-ps5",
        title="Jurassic World Evolution 3 PS5 Edition",
        price_usd=22.0,
        condition="new",
    )
    ev_ps5 = evaluate_listing(ps5_ver, dlc_watch, temp_db)
    assert not ev_ps5.passed
    assert ev_ps5.reason.startswith("wrong_platform:")

    loaded_ver = RawListing(
        provider="universal_retail",
        external_id="loaded_jwe",
        url="https://www.loaded.com/jurassic-world-evolution-3-rebirth-pc-steam",
        title="Jurassic World Evolution 3 Rebirth Expansion PC Steam Key",
        price_usd=21.99,
        condition="new",
    )
    ev_ok = evaluate_listing(loaded_ver, dlc_watch, temp_db)
    assert ev_ok.passed


def test_walmart_browser_parser_and_routing():
    from argos.providers.registry import select_providers_for_item
    from argos.providers.walmart_browser import parse_walmart_cards

    assert queue_for_provider("walmart_browser") == "browser"
    provs = select_providers_for_item("lego", "LEGO Icons Back to the Future Time Machine 10300")
    assert "walmart_browser" in provs

    cards = [
        {
            "href": "/ip/LEGO-Icons-Back-to-the-Future-Time-Machine-10300/123456789?athbdg=L1600",
            "id": "123456789",
            "text": "Sponsored\nLEGO Icons Back to the Future Time Machine 10300\nCurrent price is $170.00\n$170.00\nWas $199.99",
            "img": "https://i5.walmartimages.com/test.jpg",
        },
        {
            "href": "/ip/Sold-Out-Set/999999999",
            "id": "999999999",
            "text": "LEGO Sold Out Set\nOut of stock\n$99.99",
            "img": "",
        },
    ]
    parsed = parse_walmart_cards(cards)
    assert len(parsed) == 1
    assert parsed[0].provider == "walmart_browser"
    assert parsed[0].external_id == "123456789"
    assert parsed[0].price_usd == 170.0
    assert parsed[0].url == "https://www.walmart.com/ip/LEGO-Icons-Back-to-the-Future-Time-Machine-10300/123456789"


@pytest.mark.asyncio
async def test_target_browser_parser_and_ocr_fallback(temp_db):
    from argos.providers.registry import select_providers_for_item
    from argos.providers.target_browser import extract_target_listings_via_ocr, parse_target_cards

    assert queue_for_provider("target_browser") == "browser"
    provs = select_providers_for_item("lego", "LEGO Icons Back to the Future Time Machine 10300")
    assert "target_browser" in provs

    cards = [
        {
            "href": "/p/lego-icons-back-to-the-future-time-machine-10300/-/A-84292116#lnk=sametab",
            "text": "LEGO Icons Back to the Future Time Machine 10300\n$170.99\nReg $199.99",
            "img": "https://target.scene7.com/is/image/Target/GUEST_123",
        },
        {
            "href": "/p/lego-out-of-stock/-/A-11111111",
            "text": "LEGO Out of Stock\nOut of stock\n$49.99",
            "img": "",
        },
    ]
    parsed = parse_target_cards(cards)
    assert len(parsed) == 1
    assert parsed[0].provider == "target_browser"
    assert parsed[0].external_id == "84292116"
    assert parsed[0].price_usd == 170.99

    fake_ocr = {"items": [{"title": "LEGO Icons Back to the Future Time Machine 10300", "price_usd": 170.99, "in_stock": True}]}
    with patch("argos.providers.target_browser.chat_vision_json", new=AsyncMock(return_value=fake_ocr)):
        ocr_rows = await extract_target_listings_via_ocr(b"fakepng", "https://www.target.com/s?searchTerm=LEGO+10300", "LEGO 10300", temp_db)
        assert len(ocr_rows) == 1
        assert ocr_rows[0].price_usd == 170.99
        assert ocr_rows[0].provider == "target_browser"


@pytest.mark.asyncio
async def test_adaptive_browser_domain_pacing_and_cooldown(temp_db):
    from argos.providers.browser_utils import (
        record_browser_domain_challenge,
        record_browser_domain_success,
        wait_or_check_browser_domain,
    )

    # 3 consecutive successes speed up from default 45s -> 38.2s
    assert record_browser_domain_success("walmart.com") == 45.0
    assert record_browser_domain_success("walmart.com") == 45.0
    faster_gap = record_browser_domain_success("walmart.com")
    assert faster_gap < 45.0

    # Challenge doubles gap and activates 30m cooldown
    new_gap, cd_mins = record_browser_domain_challenge("walmart.com")
    assert new_gap >= faster_gap * 2.0 - 0.1
    assert cd_mins == 30

    err = await wait_or_check_browser_domain("walmart.com")
    assert err is not None
    assert "cooldown" in err


def test_url_in_deal_mode_preserves_deal_mode(temp_db):
    from argos.inductor import enqueue_item_research

    item_id = enqueue_item_research(
        "https://www.homedepot.com/p/Milwaukee-M18-FUEL-Blower-2724-20/302752040",
        temp_db,
        watch_mode="deal",
    )
    with get_session() as session:
        it = session.get(WatchItem, item_id)
        assert it is not None
        assert it.watch_mode == "deal"
        assert it.watch_url == "https://www.homedepot.com/p/Milwaukee-M18-FUEL-Blower-2724-20/302752040"
        assert it.category == "researching"


def test_patch_in_stock_to_deal_queues_reinduct_and_expands_providers(tmp_path):
    from fastapi.testclient import TestClient
    from argos.api import create_app
    from argos.config import Settings
    from argos.db import init_db

    db_url = f"sqlite:///{tmp_path / 'test_switch_mode.db'}"
    cfg = Settings(database_url=db_url, argos_require_auth=False, enable_queue_dispatch=False)
    init_db(db_url)
    app = create_app(settings=cfg, enable_background=False)
    with TestClient(app) as tc:
        with get_session() as session:
            item = WatchItem(
                name="Milwaukee M18 Blower",
                raw_request="https://www.homedepot.com/p/Milwaukee-M18-FUEL-Blower-2724-20/302752040",
                category="tools",
                watch_mode="in_stock",
                watch_url="https://www.homedepot.com/p/Milwaukee-M18-FUEL-Blower-2724-20/302752040",
                active_providers=["stock_page"],
                research_status="ready",
                retail_baseline_usd=None,
            )
            session.add(item)
            session.flush()
            item_id = item.id

        res = tc.patch(f"/api/items/{item_id}", json={"watch_mode": "deal"})
        assert res.status_code == 200
        body = res.json()
        assert body["watch_mode"] == "deal"
        assert body["research_status"] == "queued"
        assert body["active_providers"] != ["stock_page"]
        assert len(body["active_providers"]) > 1

