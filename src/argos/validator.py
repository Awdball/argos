"""Automated end-to-end functional validator and live data hygiene auditor for Argos."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from argos.companion import build_item_companion_view
from argos.config import Settings
from argos.db import get_session, init_db
from argos.inductor import enqueue_item_research, induct_item, process_queued_item_research
from argos.models import Listing, PriceBenchmark, ProviderGap, User, WatchItem
from argos.providers.base import RawListing
from argos.providers.link_resolver import is_non_retail_source_url
from argos.providers.registry import list_providers, load_all_providers
from argos.providers.stock_page import StockPageStatus
from argos.scheduler import apply_listing_feedback, run_item_scan_now
from argos.wishlist_edge import _retail_options_for_public, build_public_wishlist_snapshot


def audit_live_data(session: Session, settings: Settings) -> List[Dict[str, Any]]:
    """Run read-only functional integrity checks against the active database and provider config."""
    checks: List[Dict[str, Any]] = []
    t0 = time.perf_counter()

    providers = list_providers(settings)
    configured = [p for p in providers if p.get("configured")]
    checks.append(
        {
            "name": "providers_ready",
            "passed": len(configured) >= 5,
            "detail": f"{len(configured)}/{len(providers)} providers configured",
            "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    )

    items = session.scalars(
        select(WatchItem)
        .where(WatchItem.status != "archived")
        .options(
            selectinload(WatchItem.benchmarks),
            selectinload(WatchItem.listings),
            selectinload(WatchItem.run_states),
        )
    ).all()

    bad_wl_links: List[str] = []
    bad_benchmarks: List[str] = []
    bad_stock_watches: List[str] = []
    missing_targets: List[str] = []
    failed_research: List[str] = []

    t_audit = time.perf_counter()
    for it in items:
        if it.research_status == "failed":
            failed_research.append(f"#{it.id} {it.name[:40]}")
        if getattr(it, "watch_mode", "deal") == "in_stock":
            has_url = (getattr(it, "watch_url", "") or "").startswith(("http://", "https://"))
            providers = list(getattr(it, "active_providers", None) or [])
            if not has_url and providers == ["stock_page"]:
                bad_stock_watches.append(f"#{it.id} {it.name[:40]} stock_page-only watch missing watch_url")
        else:
            if it.research_status == "ready" and it.new_deal_target_usd is None and it.used_deal_target_usd is None:
                missing_targets.append(f"#{it.id} {it.name[:40]}")

        for bm in it.benchmarks or []:
            if bm.market_type == "new" and is_non_retail_source_url(bm.url or bm.source or ""):
                bad_benchmarks.append(f"#{it.id} {bm.source} ({(bm.url or '')[:60]})")

        if it.is_wishlisted:
            opts = _retail_options_for_public(it)
            for opt in opts:
                if is_non_retail_source_url(opt.get("url") or opt.get("domain") or ""):
                    bad_wl_links.append(f"#{it.id} {it.name[:35]} -> {opt.get('url', '')[:60]}")

    audit_ms = round((time.perf_counter() - t_audit) * 1000, 1)
    checks.extend(
        [
            {
                "name": "wishlist_retailer_links_hygiene",
                "passed": len(bad_wl_links) == 0,
                "detail": "All wishlisted items point only to retail vendors"
                if not bad_wl_links
                else f"Non-retail links found: {', '.join(bad_wl_links[:5])}",
                "duration_ms": audit_ms,
            },
            {
                "name": "retail_benchmarks_hygiene",
                "passed": len(bad_benchmarks) == 0,
                "detail": "Zero forum/discussion URLs in retail benchmarks"
                if not bad_benchmarks
                else f"Non-retail benchmarks found: {', '.join(bad_benchmarks[:5])}",
                "duration_ms": audit_ms,
            },
            {
                "name": "in_stock_watch_integrity",
                "passed": len(bad_stock_watches) == 0,
                "detail": "All availability watches have valid providers or direct stock URLs"
                if not bad_stock_watches
                else "; ".join(bad_stock_watches[:5]),
                "duration_ms": audit_ms,
            },
            {
                "name": "deal_watch_targets_and_research",
                "passed": len(missing_targets) == 0 and len(failed_research) == 0,
                "detail": f"Checked {len(items)} active watches — all researched with valid targets"
                if not (missing_targets or failed_research)
                else f"Missing targets: {missing_targets[:3]}; Failed: {failed_research[:3]}",
                "duration_ms": audit_ms,
            },
        ]
    )
    return checks


async def _run_isolated_synthetic_checks() -> List[Dict[str, Any]]:
    """Run isolated end-to-end functional scenarios in a fresh temporary SQLite database."""
    results: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="argos-validate-") as tmp:
        db_url = f"sqlite:///{Path(tmp) / 'validate.db'}"
        init_db(db_url)
        settings = Settings(database_url=db_url, enable_telegram=False, enable_scheduler=False, argos_require_auth=True)

        # 1. Stock Monitor: OOS -> In-Stock regardless of price -> OOS reset -> Re-alert
        t0 = time.perf_counter()
        try:
            stock_state = {"in_stock": False, "price": 2499.0}

            async def fake_fetch(url: str, cfg: Settings):
                return (
                    StockPageStatus(
                        in_stock=stock_state["in_stock"],
                        reason="Simulated Stock Check",
                        title="Test Precision Upper",
                        price_usd=stock_state["price"],
                        image_url="",
                    ),
                    None,
                )

            alerts: List[str] = []

            async def fake_alert(wid: int, lid: int, reason: str):
                alerts.append(reason)
                return len(alerts)

            with (
                patch("argos.inductor.fetch_stock_page", side_effect=fake_fetch),
                patch("argos.providers.stock_page.fetch_stock_page", side_effect=fake_fetch),
            ):
                wid = await induct_item(
                    "https://shop.example.com/upper-receiver",
                    settings,
                    watch_mode="in_stock",
                    watch_url="https://shop.example.com/upper-receiver",
                    max_price_usd=None,
                    fetch_image=False,
                    auto_activate=True,
                )
                with get_session() as s:
                    it = s.get(WatchItem, wid)
                    assert it is not None and it.new_deal_target_usd is None
                r1 = await run_item_scan_now(wid, settings=settings, alert_cb=fake_alert)
                assert r1["new_alerts"] == 0
                stock_state["in_stock"] = True
                r2 = await run_item_scan_now(wid, settings=settings, alert_cb=fake_alert)
                assert r2["new_alerts"] == 1 and alerts[-1] == "back_in_stock"
                stock_state["in_stock"] = False
                await run_item_scan_now(wid, settings=settings, alert_cb=fake_alert)
                stock_state["in_stock"] = True
                r4 = await run_item_scan_now(wid, settings=settings, alert_cb=fake_alert)
                assert r4["new_alerts"] == 1 and len(alerts) == 2

            results.append(
                {
                    "name": "e2e_stock_monitor_transition",
                    "passed": True,
                    "detail": "OOS -> In-Stock alerted regardless of price, reset on OOS, and re-alerted cleanly",
                    "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
                }
            )
        except Exception as exc:
            results.append(
                {
                    "name": "e2e_stock_monitor_transition",
                    "passed": False,
                    "detail": f"{type(exc).__name__}: {exc}",
                    "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
                }
            )

        # 2. Deal Hunter: User Target Price honored & Reddit excluded from retail links
        t1 = time.perf_counter()
        try:
            async def fake_search(q: str, cfg: Settings, max_results: int = 6):
                ql = q.lower()
                if "site:uspatriottactical.com" in ql:
                    return [{"url": "https://uspatriottactical.com/atom-lt", "title": "US Patriot Atom", "snippet": "$289"}]
                if "best place to buy" in ql:
                    return [{"url": "https://www.reddit.com/r/arcteryx/comments/abc/buy_guide/", "title": "Where to buy", "snippet": "Try Arc'teryx or US Patriot Tactical"}]
                return [
                    {"url": "https://www.reddit.com/r/arcteryx/comments/xyz/prices/", "title": "Are prices high? $300", "snippet": "$300"},
                    {"url": "https://arcteryx.com/us/en/shop/mens/atom-hoody-9556", "title": "Arc'teryx Atom Hoody - $300", "snippet": "$300"},
                ]

            async def fake_cl(*args, **kwargs):
                return []

            async def fake_cffi(url: str, timeout: float = 6.0):
                return (200, "<html><title>Arc'teryx Atom Hoody</title></html>")

            async def fake_chat(sys_p: str, user_p: str, cfg: Settings, timeout_seconds: int = 90):
                sp = sys_p.lower()
                if "validate product names" in sp:
                    return {"canonical_name": "Arc'teryx Atom Hoody Gen 2.1", "brand": "Arc'teryx", "part_number": "9556", "confidence": "high"}
                if "sector tag" in sp:
                    return {"sector": "outdoor_camping"}
                if "deal-pricing analyst" in sp:
                    return {
                        "search_queries": ["Arc'teryx Atom Hoody"],
                        "required_tokens": ["arcteryx", "atom"],
                        "negative_keywords": ["vest"],
                        "bundle_components": [],
                        "retail_baseline_usd": 300.0,
                        "msrp_source_url": "https://www.reddit.com/r/arcteryx/comments/xyz/prices/",
                        "new_deal_target_usd": 265.0,
                        "used_deal_target_usd": 240.0,
                        "deal_likelihood": "Moderate",
                        "induction_summary": "Arc'teryx Atom Hoody.",
                    }
                if "community/forum" in sp:
                    return {
                        "trusted_retailers": [
                            {"name": "Reddit", "domain": "reddit.com", "notes": "Forum", "uncommon": False},
                            {"name": "Arc'teryx", "domain": "arcteryx.com", "notes": "Official store", "uncommon": False},
                            {"name": "US Patriot Tactical", "domain": "uspatriottactical.com", "notes": "Dealer", "uncommon": True},
                        ]
                    }
                return None

            with (
                patch("argos.inductor.search_web", side_effect=fake_search),
                patch("argos.inductor._probe_craigslist_sample", side_effect=fake_cl),
                patch("argos.inductor.fetch_html_curl_cffi", side_effect=fake_cffi),
                patch("argos.inductor.chat_json", side_effect=fake_chat),
            ):
                queued_id = enqueue_item_research(
                    "Arc'teryx Atom Hoody",
                    settings,
                    max_price_usd=210.0,
                    is_wishlisted=True,
                    wishlist_visibility="all_users",
                )
                await process_queued_item_research(queued_id, settings, fetch_image=False)

                with get_session() as s:
                    it = s.scalar(
                        select(WatchItem)
                        .where(WatchItem.id == queued_id)
                        .options(selectinload(WatchItem.benchmarks), selectinload(WatchItem.listings), selectinload(WatchItem.claim), selectinload(WatchItem.run_states))
                    )
                    assert it is not None
                    assert it.new_deal_target_usd == 210.0, f"Expected user target 210.0, got {it.new_deal_target_usd}"
                    assert it.used_deal_target_usd is not None and it.used_deal_target_usd <= 210.0
                    bm_urls = [b.url for b in it.benchmarks]
                    assert all("reddit.com" not in (u or "").lower() for u in bm_urls), f"Reddit benchmark leaked: {bm_urls}"

                    view = build_item_companion_view(it, {}, settings)
                    assert all("reddit.com" not in r["domain"] for r in view["retailer_matrix"])

                    owner = s.get(User, it.user_id)
                    assert owner is not None
                    owner.public_wishlist_token = "wl_validate_tok_12345"
                    s.flush()
                    snap = build_public_wishlist_snapshot(s, owner)
                    snap_item = snap["items"][0]
                    assert "reddit.com" not in snap_item["buy_url"].lower()
                    assert len(snap_item["retailer_options"]) >= 2
                    assert snap_item["target_price_usd"] == 210.0

            results.append(
                {
                    "name": "e2e_deal_target_and_wishlist_links",
                    "passed": True,
                    "detail": "Honored $210 user target through queue->induction, blocked Reddit from benchmarks/wishlist, exposed 2+ retail options",
                    "duration_ms": round((time.perf_counter() - t1) * 1000, 1),
                }
            )
        except Exception as exc:
            results.append(
                {
                    "name": "e2e_deal_target_and_wishlist_links",
                    "passed": False,
                    "detail": f"{type(exc).__name__}: {exc}",
                    "duration_ms": round((time.perf_counter() - t1) * 1000, 1),
                }
            )

        # 3. API Health + Anti-Spoiler Wishlist + Listing Feedback Quiesce
        t2 = time.perf_counter()
        try:
            from argos.api import create_app

            app = create_app(settings, enable_background=False)
            with TestClient(app) as client:
                h = client.get("/api/health")
                assert h.status_code == 200
                with get_session() as s:
                    admin = s.scalars(select(User).order_by(User.id.asc())).first()
                    assert admin is not None
                    tok = admin.api_token
                wl = client.get("/api/wishlists", headers={"Authorization": f"Bearer {tok}"})
                assert wl.status_code == 200
                with get_session() as s:
                    lst = Listing(
                        watch_item_id=1,
                        provider="universal_retail",
                        external_id="val-test-1",
                        url="https://shop.example.com/item-1",
                        title="Item 1",
                        price_usd=100.0,
                        landed_cost_usd=100.0,
                        condition="new",
                        state="new",
                    )
                    s.add(lst)
                    s.flush()
                    lid = lst.id
                    fb = apply_listing_feedback(s, lid, "expired", settings)
                    assert fb is not None and fb["state"] == "quiesced_expired"

            results.append(
                {
                    "name": "e2e_api_wishlist_and_feedback",
                    "passed": True,
                    "detail": "Health, authenticated wishlists, and expired listing feedback validated via FastAPI TestClient",
                    "duration_ms": round((time.perf_counter() - t2) * 1000, 1),
                }
            )
        except Exception as exc:
            results.append(
                {
                    "name": "e2e_api_wishlist_and_feedback",
                    "passed": False,
                    "detail": f"{type(exc).__name__}: {exc}",
                    "duration_ms": round((time.perf_counter() - t2) * 1000, 1),
                }
            )

        # 4. Vendor Verification Gate: Reject Slickdeals/snippet false positives (price mismatch / OOS), verify matching live vendor
        t3 = time.perf_counter()
        try:
            import httpx
            from argos.providers.vendor_verifier import verify_deal_at_vendor
            from argos.scoring import evaluate_listing

            item_v = WatchItem(
                id=99,
                name="Milwaukee M18 Fuel Blower",
                raw_request="Milwaukee M18 Fuel Blower",
                required_tokens=["milwaukee", "blower"],
                negative_keywords=["battery only"],
                new_deal_target_usd=150.0,
                retail_baseline_usd=199.0,
            )
            fake_raw = RawListing(
                provider="slickdeals",
                external_id="val-sd-1",
                url="https://vendor.example.com/blower",
                title="Milwaukee M18 Fuel Blower",
                price_usd=99.0,
                condition="new",
                market_type="retail",
                is_verified=False,
            )
            ev0 = evaluate_listing(fake_raw, item_v, settings)
            assert ev0.passed is True

            def _bad_vendor(_req: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    text='<html><script type="application/ld+json">{"@type":"Product","name":"Milwaukee M18 Fuel Blower","offers":{"@type":"Offer","price":"189.00","availability":"https://schema.org/InStock"}}</script></html>',
                )

            async with httpx.AsyncClient(transport=httpx.MockTransport(_bad_vendor)) as client:
                ok_bad, _r_bad, ev_bad = await verify_deal_at_vendor(fake_raw, item_v, ev0, settings, client=client)
            assert ok_bad is False and ev_bad.passed is False

            def _good_vendor(_req: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    text='<html><script type="application/ld+json">{"@type":"Product","name":"Milwaukee M18 Fuel Blower","offers":{"@type":"Offer","price":"139.00","availability":"https://schema.org/InStock"}}</script></html>',
                )

            fake_raw.price_usd = 135.0
            ev1 = evaluate_listing(fake_raw, item_v, settings)
            async with httpx.AsyncClient(transport=httpx.MockTransport(_good_vendor)) as client:
                ok_good, _r_good, ev_good = await verify_deal_at_vendor(fake_raw, item_v, ev1, settings, client=client)
            assert ok_good is True and ev_good.passed is True and fake_raw.price_usd == 139.0

            results.append(
                {
                    "name": "e2e_vendor_deal_verification",
                    "passed": True,
                    "detail": "Rejected inflated/stale vendor price ($189 vs $99) and confirmed live vendor price ($139) + stock",
                    "duration_ms": round((time.perf_counter() - t3) * 1000, 1),
                }
            )
        except Exception as exc:
            results.append(
                {
                    "name": "e2e_vendor_deal_verification",
                    "passed": False,
                    "detail": f"{type(exc).__name__}: {exc}",
                    "duration_ms": round((time.perf_counter() - t3) * 1000, 1),
                }
            )

    return results


def run_synthetic_suite_subprocess(timeout_seconds: int = 30) -> List[Dict[str, Any]]:
    """Run synthetic E2E checks in an isolated subprocess so active DB globals are never mutated."""
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "argos.validator", "--synthetic-only", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        out_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        if out_lines:
            data = json.loads(out_lines[-1])
            if isinstance(data, list):
                return data
        return [
            {
                "name": "synthetic_suite_runner",
                "passed": False,
                "detail": f"Subprocess exited {proc.returncode}: {(proc.stderr or proc.stdout)[:300]}",
                "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        ]
    except Exception as exc:
        return [
            {
                "name": "synthetic_suite_runner",
                "passed": False,
                "detail": f"{type(exc).__name__}: {exc}",
                "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        ]


def run_full_validation(settings: Settings, include_live_audit: bool = True) -> Dict[str, Any]:
    """Execute isolated E2E functional checks and (optionally) live DB integrity audit."""
    synthetic_checks = run_synthetic_suite_subprocess()
    live_checks: List[Dict[str, Any]] = []
    if include_live_audit:
        with get_session() as session:
            live_checks = audit_live_data(session, settings)
    all_checks = synthetic_checks + live_checks
    passed = sum(1 for c in all_checks if c.get("passed"))
    failed = len(all_checks) - passed
    return {
        "ok": failed == 0,
        "summary": {
            "total": len(all_checks),
            "passed": passed,
            "failed": failed,
        },
        "synthetic_checks": synthetic_checks,
        "live_audit_checks": live_checks,
    }


def run_cli(argv: List[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Argos functional E2E validator & live audit")
    parser.add_argument("--synthetic-only", action="store_true", help="Run only isolated temporary-DB E2E checks")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    if args.synthetic_only:
        res = asyncio.run(_run_isolated_synthetic_checks())
        if args.json:
            print(json.dumps(res))
        else:
            for c in res:
                mark = "PASS" if c["passed"] else "FAIL"
                print(f"[{mark}] {c['name']} ({c['duration_ms']}ms): {c['detail']}")
        sys.exit(0 if all(c["passed"] for c in res) else 1)

    settings = Settings()
    init_db(settings.database_url)
    report = run_full_validation(settings, include_live_audit=True)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for group_label, group in (
            ("Synthetic E2E", report["synthetic_checks"]),
            ("Live DB Audit", report["live_audit_checks"]),
        ):
            print(f"=== {group_label} ===")
            for c in group:
                mark = "PASS" if c["passed"] else "FAIL"
                print(f"[{mark}] {c['name']} ({c['duration_ms']}ms): {c['detail']}")
        s = report["summary"]
        print(f"Summary: {s['passed']}/{s['total']} checks passed")
    sys.exit(0 if report["ok"] else 1)


if __name__ == "__main__":
    run_cli()
