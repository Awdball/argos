"""Tests for Phase 1: multi-user accounts, auth tokens, and per-user locales."""

import pytest
from fastapi.testclient import TestClient

from argos.api import create_app
from argos.config import Settings
from argos.db import get_session, init_db
from argos.geo import settings_for_user
from argos.models import User, WatchItem
from argos.providers.base import ProviderCapabilities, ProviderResult, RawListing
from argos.scheduler import run_provider_for_item


def test_user_creation_login_locale_and_isolation(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'users.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    async def fake_geocode(postal: str):
        if postal == "78701":
            return 30.2672, -97.7431
        return None

    monkeypatch.setattr("argos.api.geocode_postal", fake_geocode)
    client = TestClient(create_app(settings))

    # Default admin user seeded on init_db
    users = client.get("/api/users").json()
    assert len(users) == 1
    assert users[0]["username"] == "reed"
    assert users[0]["is_admin"] is True

    # Create a family account in Austin, TX (78701)
    r_create = client.post(
        "/api/users",
        json={
            "username": "mom",
            "display_name": "Mom",
            "password": "family-password",
            "home_postal": "78701",
            "craigslist_site": "austin",
            "facebook_city_slug": "austin",
            "telegram_chat_id": 999888,
        },
    )
    assert r_create.status_code == 200
    mom = r_create.json()
    assert mom["home_lat"] == 30.2672
    assert mom["home_lon"] == -97.7431
    assert mom["api_token"].startswith("argos_")

    # Login with username + password
    r_bad = client.post("/api/auth/login", json={"username": "mom", "password": "wrong"})
    assert r_bad.status_code == 401
    r_ok = client.post("/api/auth/login", json={"username": "mom", "password": "family-password"})
    assert r_ok.status_code == 200
    mom_token = r_ok.json()["api_token"]

    # Induct item under Mom's Bearer token -> owned by Mom!
    r_ind = client.post(
        "/api/items/induct",
        headers={"Authorization": f"Bearer {mom_token}"},
        json={
            "raw_request": "KitchenAid Stand Mixer",
            "fetch_image": False,
            "override_payload": {"name": "KitchenAid Stand Mixer", "category": "kitchen"},
        },
    )
    assert r_ind.status_code == 200
    created_item = r_ind.json()
    assert created_item["user_id"] == mom["id"]

    # Dashboard filtered by user_id returns Mom's items and Austin ZIP
    dash_mom = client.get(f"/api/dashboard?user_id={mom['id']}").json()
    assert dash_mom["home_postal"] == "78701"
    assert len(dash_mom["items"]) == 1
    assert dash_mom["items"][0]["owner"]["username"] == "mom"

    # Non-admin user cannot edit Reed's profile
    reed_id = users[0]["id"]
    r_forbid = client.patch(
        f"/api/users/{reed_id}",
        headers={"Authorization": f"Bearer {mom_token}"},
        json={"home_postal": "90210"},
    )
    assert r_forbid.status_code == 403


@pytest.mark.asyncio
async def test_scheduler_uses_owner_locale_settings(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'locale_sched.db'}"
    init_db(db_url)
    base_settings = Settings(
        database_url=db_url,
        enable_telegram=False,
        home_postal="76227",
        craigslist_site="dallas",
    )

    with get_session() as session:
        mom = User(
            username="mom",
            display_name="Mom",
            api_token="argos_test_mom",
            home_postal="78701",
            home_lat=30.2672,
            home_lon=-97.7431,
            craigslist_site="austin",
            facebook_city_slug="austin",
        )
        session.add(mom)
        session.flush()
        item = WatchItem(
            user_id=mom.id,
            name="Stand Mixer",
            raw_request="Stand Mixer",
            status="active",
        )
        session.add(item)
        session.flush()
        item_id = item.id

    observed = {}

    class DummyProvider:
        capabilities = ProviderCapabilities(
            name="craigslist", display_name="CL", market_type="secondhand"
        )

        def is_configured(self, s):
            return True

        async def search(self, watch_item, s):
            observed["postal"] = s.home_postal
            observed["cl_site"] = s.craigslist_site
            observed["lat"] = s.home_lat
            return ProviderResult(listings=[], api_calls=1)

    monkeypatch.setattr("argos.scheduler.get_provider", lambda name: DummyProvider())
    await run_provider_for_item(item_id, "craigslist", base_settings)
    assert observed == {"postal": "78701", "cl_site": "austin", "lat": 30.2672}
