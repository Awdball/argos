"""Tests for the automated Argos E2E functional validator & live audit endpoint."""

import pytest
from fastapi.testclient import TestClient

from argos.api import create_app
from argos.config import Settings
from argos.db import get_session, init_db
from argos.models import PriceBenchmark, User, WatchItem
from argos.validator import audit_live_data, run_full_validation


def test_validator_synthetic_e2e_and_live_audit(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'val_api.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False, enable_scheduler=False, argos_require_auth=True)

    with get_session() as s:
        u = s.query(User).first()
        assert u is not None
        tok = u.api_token
        it = WatchItem(
            user_id=u.id,
            name="Arc'teryx Jacket",
            raw_request="Arc'teryx Jacket",
            retail_baseline_usd=300.0,
            new_deal_target_usd=250.0,
            is_wishlisted=True,
            wishlist_visibility="all_users",
            trusted_retailers=[{"name": "Arc'teryx", "domain": "arcteryx.com"}],
            status="active",
            research_status="ready",
        )
        s.add(it)
        s.flush()
        s.add(
            PriceBenchmark(
                watch_item_id=it.id,
                source="www.reddit.com",
                market_type="new",
                price_usd=300.0,
                url="https://www.reddit.com/r/arcteryx/comments/1q842pz/prices/",
                title="Reddit thread",
            )
        )
        s.flush()
        audit_bad = audit_live_data(s, settings)
        bm_check = next(c for c in audit_bad if c["name"] == "retail_benchmarks_hygiene")
        wl_check = next(c for c in audit_bad if c["name"] == "wishlist_retailer_links_hygiene")
        assert bm_check["passed"] is False
        assert wl_check["passed"] is True  # _retail_options_for_public already filters Reddit out!

        s.query(PriceBenchmark).filter_by(watch_item_id=it.id).delete()
        s.flush()

    report = run_full_validation(settings, include_live_audit=True)
    assert report["ok"] is True
    assert report["summary"]["failed"] == 0
    assert len(report["synthetic_checks"]) == 4

    app = create_app(settings, enable_background=False)
    with TestClient(app) as client:
        res = client.post("/api/admin/validate", headers={"Authorization": f"Bearer {tok}"})
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["summary"]["passed"] == body["summary"]["total"]


@pytest.mark.asyncio
async def test_scheduler_skips_unresearched_deal_and_companion_emits_provenance(tmp_path):
    from argos.companion import build_item_companion_view
    from argos.scheduler import SchedulerService

    db_url = f"sqlite:///{tmp_path / 'sched_prov.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False, enable_scheduler=False)

    with get_session() as s:
        u = s.query(User).first()
        queued = WatchItem(
            user_id=u.id,
            name="LEGO Art LOVE 31214",
            raw_request="LEGO Art LOVE 31214",
            research_status="queued",
            watch_mode="deal",
            active_providers=["salterracing"],
            status="active",
        )
        ready = WatchItem(
            user_id=u.id,
            name="LEGO Art LOVE 31214",
            raw_request="LEGO Art LOVE 31214",
            retail_baseline_usd=79.99,
            new_deal_target_usd=65.0,
            research_status="ready",
            watch_mode="deal",
            trusted_retailers=[{"name": "LEGO", "domain": "lego.com", "url": "https://www.lego.com/en-us/product/love-31214"}],
            status="active",
        )
        s.add_all([queued, ready])
        s.flush()
        s.add(
            PriceBenchmark(
                watch_item_id=ready.id,
                source="msrp_induction",
                market_type="new",
                price_usd=79.99,
                url="https://www.lego.com/en-us/product/love-31214",
                title="LOVE 31214",
            )
        )
        s.flush()
        ready_id = ready.id

    svc = SchedulerService(settings)
    res = await svc.run_due_checks()
    assert all(r["watch_item_id"] != 1 for r in res)

    with get_session() as s:
        it = s.get(WatchItem, ready_id)
        view = build_item_companion_view(it, {}, settings)
        assert view["retail_baseline_provenance"]
        assert "lego.com" in view["retail_baseline_provenance"][0]
        assert view["retailer_matrix"][0]["source_detail"]
        assert "MSRP" in view["retailer_matrix"][0]["source_detail"]
