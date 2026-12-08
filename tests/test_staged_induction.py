"""Tests for 4-stage induction pipeline and strict steep-discount AI vetting."""

import pytest

from argos.config import Settings
from argos.db import get_session, init_db
from argos.inductor import _filter_msrp_outliers, induct_item
from argos.models import PriceBenchmark, WatchItem
from argos.providers.base import RawListing
from argos.scoring import EvaluationResult, vet_deal_with_ai


def test_filter_msrp_outliers_drops_accessories_and_low_prices():
    hits = [
        {"title": "Holley 4150 Rebuild Gasket Kit", "url": "https://www.summitracing.com/parts/kit", "snippet": "$29.95"},
        {"title": "Holley 0-4779S 750 CFM Double Pumper", "url": "https://www.holley.com/products/0-4779S", "snippet": "MSRP $775.04"},
        {"title": "Holley 0-4779S Carburetor", "url": "https://www.summitracing.com/parts/hly-0-4779s", "snippet": "$719.95"},
        {"title": "PriceHistory Holley 0-4779S", "url": "https://pricehistory.app/p/4779s", "snippet": "$199.99"},
    ]
    prices, src_url = _filter_msrp_outliers(hits, "Holley 0-4779S 750 CFM Carburetor", "0-4779S")
    assert prices == [775.04, 719.95]
    assert src_url == "https://www.holley.com/products/0-4779S"


@pytest.mark.asyncio
async def test_staged_induction_validates_sector_msrp_and_probes_retailers(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'staged.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    async def fake_search_web(query, s, max_results=6):
        q = query.lower()
        if "site:acehardware.com" in q:
            return []  # Ace Hardware does NOT carry Aeromotive 13304 -> should be dropped!
        if "site:summitracing.com" in q:
            return [{"title": "Aeromotive 13304", "url": "https://www.summitracing.com/parts/aei-13304", "snippet": "$281.64"}]
        if "msrp" in q:
            return [
                {"title": "Aeromotive 13304 X1 Fuel Pressure Regulator", "url": "https://aeromotiveinc.com/13304", "snippet": "MSRP $281.64"},
                {"title": "Aeromotive 13304 Rebuild Kit", "url": "https://www.summitracing.com/parts/kit", "snippet": "$34.95"},
            ]
        return [{"title": "Aeromotive 13304 Fuel Pressure Regulator", "url": "https://www.summitracing.com/parts/aei-13304", "snippet": "$281.64"}]

    async def fake_cl_probe(*args, **kwargs):
        return []

    async def fake_chat_json(sys_p, user_p, s, timeout_seconds=90):
        if "validate product names" in sys_p.lower():
            return {
                "canonical_name": "Aeromotive 13304 X1 Fuel Pressure Regulator",
                "brand": "Aeromotive",
                "part_number": "13304",
                "corrected_spelling": True,
                "confidence": "high",
            }
        if "sector tag" in sys_p.lower():
            return {"sector": "automotive_performance"}
        if "deal-pricing analyst" in sys_p.lower():
            return {
                "search_queries": ["Aeromotive 13304"],
                "required_tokens": ["aeromotive", "13304"],
                "negative_keywords": ["rebuild kit"],
                "bundle_components": [],
                "retail_baseline_usd": 281.64,
                "msrp_source_url": "https://aeromotiveinc.com/13304",
                "new_deal_target_usd": 250.0,
                "used_deal_target_usd": 175.0,
                "deal_likelihood": "Moderate",
                "induction_summary": "Aeromotive 13304 X1 regulator.",
            }
        if "community/forum" in sys_p.lower():
            return {
                "trusted_retailers": [
                    {"name": "Ace Hardware", "domain": "acehardware.com", "notes": "Hardware", "uncommon": False},
                    {"name": "Summit Racing", "domain": "summitracing.com", "notes": "Carries 13304", "uncommon": False},
                ]
            }
        return None

    async def fake_cffi(url, timeout=6.0):
        return (200, "<html><title>Aeromotive 13304</title></html>")

    monkeypatch.setattr("argos.inductor.search_web", fake_search_web)
    monkeypatch.setattr("argos.inductor._probe_craigslist_sample", fake_cl_probe)
    monkeypatch.setattr("argos.inductor.fetch_html_curl_cffi", fake_cffi)
    monkeypatch.setattr("argos.inductor.chat_json", fake_chat_json)

    item_id = await induct_item("Aeromotve 13304 regulater", settings, fetch_image=False)
    with get_session() as session:
        item = session.get(WatchItem, item_id)
        assert item is not None
        assert item.name == "Aeromotive 13304 X1 Fuel Pressure Regulator"
        assert item.category == "automotive_performance"
        assert item.retail_baseline_usd == 281.64
        domains = [r["domain"] for r in item.trusted_retailers]
        assert "summitracing.com" in domains
        assert "acehardware.com" not in domains
        bm = session.query(PriceBenchmark).filter_by(watch_item_id=item_id, source="msrp_induction").first()
        assert bm is not None
        assert bm.url == "https://aeromotiveinc.com/13304"


@pytest.mark.asyncio
async def test_vet_deal_blocks_unverified_steep_discount_on_timeout(monkeypatch):
    async def fake_chat_none(*args, **kwargs):
        return None

    monkeypatch.setattr("argos.scoring.chat_json", fake_chat_none)
    settings = Settings(database_url="sqlite:///:memory:", enable_telegram=False)
    item = WatchItem(
        id=1,
        name="CyberPower 1500VA Battery Backup",
        raw_request="CyberPower 1500VA",
        retail_baseline_usd=274.0,
        new_deal_target_usd=180.0,
    )

    # $25 vs $274 MSRP (>55% off) must NOT fail open when Ollama times out
    steep_raw = RawListing("homedepot", "1", "https://homedepot.com/p/1", "CyberPower 1500VA", price_usd=25.0)
    steep_eval = EvaluationResult(True, 25.0, 95.0, "$25")
    res_steep = await vet_deal_with_ai(steep_raw, item, steep_eval, settings)
    assert res_steep.passed is False
    assert "unverified_steep_discount" in res_steep.reason

    # Normal discount ($160 vs $274 MSRP) still fails open on timeout
    norm_raw = RawListing("homedepot", "2", "https://homedepot.com/p/2", "CyberPower 1500VA", price_usd=160.0)
    norm_eval = EvaluationResult(True, 160.0, 65.0, "$160")
    res_norm = await vet_deal_with_ai(norm_raw, item, norm_eval, settings)
    assert res_norm.passed is True


@pytest.mark.asyncio
async def test_stage3_drops_404_benchmark_urls(monkeypatch):
    from argos.inductor import _stage3_research_msrp_and_targets

    async def fake_search(q, settings, max_results=6):
        return [
            {
                "url": "https://www.microcenter.com/product/618859/dead-kit",
                "title": "Dead 64GB DDR4 Kit - $344.99",
                "snippet": "64GB DDR4 kit $344.99",
            },
            {
                "url": "https://www.newegg.com/p/live-kit",
                "title": "Live 64GB DDR4 Kit - $438.99",
                "snippet": "64GB DDR4 kit $438.99",
            },
        ]

    async def fake_cl(*args, **kwargs):
        return []

    async def fake_cffi(url, timeout=6.0):
        if "618859" in url:
            return (404, "<html><title>404 Not Found</title></html>")
        return (403, "")

    async def fake_chat(*args, **kwargs):
        return {
            "search_queries": ["64GB DDR4"],
            "required_tokens": ["ddr4", "64gb"],
            "negative_keywords": ["ddr5"],
            "retail_baseline_usd": 438.99,
            "msrp_source_url": "https://www.microcenter.com/product/618859/dead-kit",
            "new_deal_target_usd": 380.0,
            "used_deal_target_usd": 300.0,
        }

    monkeypatch.setattr("argos.inductor.search_web", fake_search)
    monkeypatch.setattr("argos.inductor._probe_craigslist_sample", fake_cl)
    monkeypatch.setattr("argos.inductor.fetch_html_curl_cffi", fake_cffi)
    monkeypatch.setattr("argos.inductor.chat_json", fake_chat)

    settings = Settings(database_url="sqlite:///:memory:", enable_telegram=False)
    _plan, retail_hits, _used, _cl, resolved_url = await _stage3_research_msrp_and_targets(
        "64GB DDR4 Kit", "", "computer hardware", "64GB DDR4 Kit", settings
    )
    assert [h["url"] for h in retail_hits] == ["https://www.newegg.com/p/live-kit"]
    assert "618859" not in resolved_url


@pytest.mark.asyncio
async def test_deal_induction_honors_user_target_price_and_blocks_reddit_benchmarks(tmp_path, monkeypatch):
    from argos.inductor import enqueue_item_research, process_queued_item_research
    from argos.wishlist_edge import _retail_options_for_public

    db_url = f"sqlite:///{tmp_path / 'user_target.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    async def fake_search_web(q, s, max_results=6):
        ql = q.lower()
        if "best place to buy" in ql:
            return [{"url": "https://www.reddit.com/r/arcteryx/comments/buy/", "title": "Where to buy", "snippet": "Try Arc'teryx or US Patriot Tactical"}]
        if "site:uspatriottactical.com" in ql:
            return [{"url": "https://uspatriottactical.com/atom-lt", "title": "US Patriot Atom", "snippet": "$295"}]
        return [
            {"url": "https://www.reddit.com/r/arcteryx/comments/1q842pz/", "title": "Prices? $300", "snippet": "$300"},
            {"url": "https://arcteryx.com/us/en/shop/mens/atom-hoody-9556", "title": "Arc'teryx Atom Hoody - $300", "snippet": "$300"},
        ]

    async def fake_cl(*args, **kwargs):
        return []

    async def fake_cffi(url, timeout=6.0):
        return (200, "<html><title>Arc'teryx Atom Hoody</title></html>")

    captured_prompts = []

    async def fake_chat(sys_p, user_p, s, timeout_seconds=90):
        sp = sys_p.lower()
        if "validate product names" in sp:
            return {"canonical_name": "Arc'teryx Atom Hoody Gen 2.1", "brand": "Arc'teryx", "part_number": "9556", "confidence": "high"}
        if "sector tag" in sp:
            return {"sector": "outdoor_camping"}
        if "deal-pricing analyst" in sp:
            captured_prompts.append(user_p)
            return {
                "search_queries": ["Arc'teryx Atom Hoody"],
                "required_tokens": ["arcteryx", "atom"],
                "negative_keywords": ["vest"],
                "bundle_components": [],
                "retail_baseline_usd": 300.0,
                "msrp_source_url": "https://www.reddit.com/r/arcteryx/comments/1q842pz/",
                "new_deal_target_usd": 270.0,
                "used_deal_target_usd": 250.0,
                "deal_likelihood": "Moderate",
                "induction_summary": "Arc'teryx jacket.",
            }
        if "community/forum" in sp:
            return {
                "trusted_retailers": [
                    {"name": "Reddit", "domain": "reddit.com", "notes": "Discussion", "uncommon": False},
                    {"name": "Arc'teryx", "domain": "arcteryx.com", "notes": "Official store", "uncommon": False},
                    {"name": "US Patriot Tactical", "domain": "uspatriottactical.com", "notes": "Dealer", "uncommon": True},
                ]
            }
        return None

    monkeypatch.setattr("argos.inductor.search_web", fake_search_web)
    monkeypatch.setattr("argos.inductor._probe_craigslist_sample", fake_cl)
    monkeypatch.setattr("argos.inductor.fetch_html_curl_cffi", fake_cffi)
    monkeypatch.setattr("argos.inductor.chat_json", fake_chat)

    item_id = enqueue_item_research("Arc'teryx Atom Hoody", settings, max_price_usd=215.0, is_wishlisted=True)
    await process_queued_item_research(item_id, settings, fetch_image=False)

    assert any("215.00" in p for p in captured_prompts)
    with get_session() as session:
        it = session.get(WatchItem, item_id)
        assert it is not None
        assert it.new_deal_target_usd == 215.0
        assert it.used_deal_target_usd is not None and it.used_deal_target_usd <= 215.0
        assert "215" in it.induction_summary
        bm_urls = [b.url for b in it.benchmarks]
        assert all("reddit.com" not in (u or "").lower() for u in bm_urls)
        assert all("reddit.com" not in str(tr.get("domain", "")).lower() for tr in (it.trusted_retailers or []))
        opts = _retail_options_for_public(it)
        assert len(opts) >= 2
        assert all("reddit.com" not in o["url"].lower() for o in opts)
        assert opts[0]["url"] == "https://arcteryx.com/us/en/shop/mens/atom-hoody-9556"
