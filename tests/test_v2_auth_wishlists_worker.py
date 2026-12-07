"""Comprehensive tests for Argos v2: invites, email-free recovery, wishlists, anti-spoiler claims, extension clip, and background research."""

import pytest
from fastapi.testclient import TestClient

from argos.api import create_app
from argos.config import Settings
from argos.db import get_session, init_db
from argos.models import PriceBenchmark, User, WatchItem
from argos.scheduler import SchedulerService


def _make_auth_client(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'v2_auth.db'}"
    init_db(db_url)
    cfg = Settings(
        database_url=db_url,
        enable_telegram=False,
        enable_scheduler=False,
        argos_require_auth=True,
    )
    app = create_app(settings=cfg, enable_background=False)
    return app, cfg


def test_require_auth_invite_recovery_and_admin_reset(tmp_path, monkeypatch):
    async def fake_geocode(postal: str):
        return 33.2, -97.0

    monkeypatch.setattr("argos.api.geocode_postal", fake_geocode)
    app, _cfg = _make_auth_client(tmp_path)

    with TestClient(app) as admin_client:
        # Unauthenticated requests cannot read protected APIs or leak items in SPA bootstrap
        assert admin_client.get("/api/dashboard").status_code == 401
        assert admin_client.get("/api/items").status_code == 401
        html = admin_client.get("/").text
        assert '"authenticated": false' in html
        assert '"dashboard"' not in html

        # Sign in as seeded admin (reed has blank initial password; set password first via login)
        with get_session() as s:
            reed = s.query(User).filter_by(username="reed").one()
            reed_token = reed.api_token

        r_login = admin_client.post("/api/auth/login", json={"api_token": reed_token})
        assert r_login.status_code == 200
        assert admin_client.get("/api/auth/me").json()["authenticated"] is True

        # Admin issues an invite link
        r_inv = admin_client.post(
            "/api/invites",
            json={"label": "Sarah", "max_uses": 1, "expires_hours": 24},
        )
        assert r_inv.status_code == 200
        raw_inv = r_inv.json()["raw_token"]

        # Friend opens invite in separate browser client
        with TestClient(app) as sarah_client:
            r_prev = sarah_client.get(f"/api/invites/{raw_inv}")
            assert r_prev.status_code == 200
            assert r_prev.json()["label"] == "Sarah"

            r_acc = sarah_client.post(
                f"/api/invites/{raw_inv}/accept",
                json={
                    "username": "sarah",
                    "display_name": "Sarah",
                    "password": "StrongPassword123!",
                    "home_postal": "78701",
                },
            )
            assert r_acc.status_code == 200
            acc_body = r_acc.json()
            assert acc_body["user"]["username"] == "sarah"
            assert acc_body["user"]["is_admin"] is False
            codes = acc_body["recovery_codes"]
            assert len(codes) == 8

            # Single-use invite cannot be reused
            assert sarah_client.get(f"/api/invites/{raw_inv}").status_code == 404

            # Sign out and recover password using one recovery code (no email!)
            sarah_client.post("/api/auth/logout")
            assert sarah_client.get("/api/items").status_code == 401

            r_rec = sarah_client.post(
                "/api/auth/recover",
                json={
                    "username": "sarah",
                    "recovery_code": codes[0],
                    "new_password": "NewPassword456!",
                },
            )
            assert r_rec.status_code == 200
            assert r_rec.json()["remaining_recovery_codes"] == 7

            # Used recovery code is burned and rejected on replay
            sarah_client.post("/api/auth/logout")
            r_replay = sarah_client.post(
                "/api/auth/recover",
                json={
                    "username": "sarah",
                    "recovery_code": codes[0],
                    "new_password": "OtherPassword789!",
                },
            )
            assert r_replay.status_code == 401

            # New password works
            r_pw_ok = sarah_client.post(
                "/api/auth/login",
                json={"username": "sarah", "password": "NewPassword456!"},
            )
            assert r_pw_ok.status_code == 200

            # Admin issues 15-min password reset link as fallback
            sarah_id = acc_body["user"]["id"]
            r_rst = admin_client.post(f"/api/users/{sarah_id}/reset-link")
            assert r_rst.status_code == 200
            raw_rst = r_rst.json()["raw_token"]

            assert sarah_client.get(f"/api/password-reset/{raw_rst}").status_code == 200
            r_conf = sarah_client.post(
                f"/api/password-reset/{raw_rst}",
                json={"new_password": "AdminHelpedPassword99!", "regenerate_recovery_codes": False},
            )
            assert r_conf.status_code == 200
            assert sarah_client.get(f"/api/password-reset/{raw_rst}").status_code == 404


def test_wishlist_visibility_market_research_and_anti_spoiler_claims(tmp_path):
    app, _cfg = _make_auth_client(tmp_path)

    with get_session() as s:
        alice = User(username="alice", display_name="Alice", api_token="tok_alice", default_wishlist_visibility="circle")
        bob = User(username="bob", display_name="Bob", api_token="tok_bob")
        charlie = User(username="charlie", display_name="Charlie", api_token="tok_charlie")
        s.add_all([alice, bob, charlie])
        s.flush()
        alice_id, bob_id, charlie_id = alice.id, bob.id, charlie.id

    with TestClient(app) as client:
        h_alice = {"Authorization": "Bearer tok_alice"}
        h_bob = {"Authorization": "Bearer tok_bob"}
        h_charlie = {"Authorization": "Bearer tok_charlie"}

        # Alice adds Bob (not Charlie) to her Wishlist Circle
        r_circle = client.put(
            "/api/wishlists/circle",
            headers=h_alice,
            json={"default_wishlist_visibility": "circle", "viewer_ids": [bob_id]},
        )
        assert r_circle.status_code == 200

        # Alice inducts 3 wishlisted items: private, circle, all_users
        def _induct(name: str, vis: str):
            res = client.post(
                "/api/items/induct",
                headers=h_alice,
                json={
                    "raw_request": name,
                    "auto_activate": True,
                    "notify_telegram": False,
                    "fetch_image": False,
                    "is_wishlisted": True,
                    "wishlist_visibility": vis,
                    "wishlist_notes": f"Notes for {name}",
                    "override_payload": {
                        "name": name,
                        "category": "tools",
                        "retail_baseline_usd": 250.0,
                        "new_deal_target_usd": 199.0,
                        "used_deal_target_usd": 140.0,
                    },
                },
            )
            assert res.status_code == 200
            return res.json()["id"]

        priv_id = _induct("Private Gift", "private")
        circle_id = _induct("Circle Espresso Grinder", "circle")
        all_id = _induct("All Users Headlamp", "all_users")

        # Add retail benchmark research to circle item
        with get_session() as s:
            s.add(
                PriceBenchmark(
                    watch_item_id=circle_id,
                    source="amazon.com",
                    market_type="new",
                    price_usd=189.0,
                    url="https://amazon.com/grinder",
                    title="Grinder",
                )
            )

        # Bob sees circle + all_users (NOT private) with recent market research!
        wl_bob = client.get("/api/wishlists", headers=h_bob).json()
        bob_item_ids = {it["id"]: it for g in wl_bob["shared"] for it in g["items"]}
        assert priv_id not in bob_item_ids
        assert circle_id in bob_item_ids and all_id in bob_item_ids
        assert bob_item_ids[circle_id]["best_retail"]["price_usd"] == 189.0
        assert bob_item_ids[circle_id]["claim"]["claim_status"] == "Available"

        # Charlie sees ONLY all_users
        wl_charlie = client.get("/api/wishlists", headers=h_charlie).json()
        charlie_ids = {it["id"] for g in wl_charlie["shared"] for it in g["items"]}
        assert charlie_ids == {all_id}

        # Bob claims all_id anonymously
        r_claim = client.post(f"/api/wishlists/items/{all_id}/claim", headers=h_bob, json={})
        assert r_claim.status_code == 200
        assert r_claim.json()["is_claimed"] is True
        assert r_claim.json()["claimed_by_me"] is True

        # Charlie sees "Already claimed" without knowing who claimed it, and cannot double-claim or unclaim
        wl_charlie2 = client.get("/api/wishlists", headers=h_charlie).json()
        charlie_all = wl_charlie2["shared"][0]["items"][0]
        assert charlie_all["claim"]["is_claimed"] is True
        assert charlie_all["claim"]["claim_status"] == "Already claimed"
        assert charlie_all["claim"]["claimed_by_me"] is False
        assert "bob" not in str(charlie_all["claim"]).lower()
        assert client.post(f"/api/wishlists/items/{all_id}/claim", headers=h_charlie, json={}).status_code == 409
        assert client.delete(f"/api/wishlists/items/{all_id}/claim", headers=h_charlie).status_code == 403

        # Anti-spoiler check: Alice NEVER sees claim status anywhere
        wl_alice = client.get("/api/wishlists", headers=h_alice).json()
        assert wl_alice["shared"] == []
        for it in wl_alice["mine"]:
            assert "claim" not in it
        alice_items = client.get("/api/items", headers=h_alice).json()
        for it in alice_items:
            assert "claim" not in it
        assert client.post(f"/api/wishlists/items/{all_id}/claim", headers=h_alice, json={}).status_code == 403


@pytest.mark.asyncio
async def test_extension_clip_and_background_research_worker(tmp_path, monkeypatch):
    app, cfg = _make_auth_client(tmp_path)
    with get_session() as s:
        u = s.query(User).filter_by(username="reed").one()
        tok = u.api_token

    async def fake_induct_item(*, existing_item_id=None, **kwargs):
        with get_session() as s:
            item = s.get(WatchItem, existing_item_id)
            assert item is not None
            item.retail_baseline_usd = 499.0
            item.new_deal_target_usd = 425.0
            item.research_status = "ready"
            item.induction_summary = "Researched in background worker"
        return existing_item_id

    async def fake_scan(item_id, settings, alert_cb=None):
        return {"item_id": item_id, "providers_run": 0}

    monkeypatch.setattr("argos.inductor.induct_item", fake_induct_item)
    monkeypatch.setattr("argos.scheduler.run_item_scan_now", fake_scan)

    with TestClient(app) as client:
        r_clip = client.post(
            "/api/extension/clip",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "url": "https://example.com/product/widget-x",
                "title": "Widget X",
                "price_usd": 450.0,
                "watch_mode": "in_stock",
                "is_wishlisted": True,
                "wishlist_visibility": "all_users",
            },
        )
        assert r_clip.status_code == 200
        clipped = r_clip.json()
        assert clipped["research_status"] == "queued"
        assert clipped["is_wishlisted"] is True

        sched = SchedulerService(cfg)
        done_ids = await sched.run_queued_research(limit=5)
        assert done_ids == [clipped["id"]]

        items = client.get("/api/items", headers={"Authorization": f"Bearer {tok}"}).json()
        matched = next(i for i in items if i["id"] == clipped["id"])
        assert matched["research_status"] == "ready"
        assert matched["retail_baseline_usd"] == 499.0


def test_invite_locale_configured_and_geo_lookup(tmp_path, monkeypatch):
    async def fake_geocode(postal: str):
        return (30.2672, -97.7431) if postal == "78701" else None

    async def fake_lookup(postal: str):
        if postal == "78701":
            return {
                "postal": "78701",
                "city": "Austin",
                "state_abbr": "TX",
                "label": "Austin, TX",
                "lat": 30.2672,
                "lon": -97.7431,
                "suggested_slug": "austin",
            }
        return None

    monkeypatch.setattr("argos.api.geocode_postal", fake_geocode)
    monkeypatch.setattr("argos.api.lookup_postal_place", fake_lookup)
    app, _cfg = _make_auth_client(tmp_path)

    with TestClient(app) as client:
        r_geo = client.get("/api/geo/lookup?postal=78701")
        assert r_geo.status_code == 200
        assert r_geo.json()["suggested_slug"] == "austin"

        with get_session() as s:
            reed_tok = s.query(User).filter_by(username="reed").one().api_token

        inv_tok = client.post(
            "/api/invites",
            headers={"Authorization": f"Bearer {reed_tok}"},
            json={"label": "Circle", "max_uses": 2},
        ).json()["raw_token"]

        # Accept WITH postal + city -> locale_configured=True and slug derived
        r_ok = client.post(
            f"/api/invites/{inv_tok}/accept",
            json={
                "username": "alex",
                "display_name": "Alex",
                "password": "Password1234!",
                "home_postal": "78701",
                "home_city": "Austin, TX",
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["user"]["locale_configured"] is True
        assert r_ok.json()["user"]["craigslist_site"] == "austin"

        # Accept WITHOUT postal -> locale_configured=False until updated
        with TestClient(app) as client2:
            r_no_loc = client2.post(
                f"/api/invites/{inv_tok}/accept",
                json={
                    "username": "sam",
                    "display_name": "Sam",
                    "password": "Password1234!",
                },
            )
            assert r_no_loc.status_code == 200
            sam = r_no_loc.json()["user"]
            assert sam["locale_configured"] is False

            r_patch = client2.patch(
                f"/api/users/{sam['id']}",
                json={"home_postal": "78701", "home_city": "Austin, TX", "craigslist_site": "austin"},
            )
            assert r_patch.status_code == 200
            assert r_patch.json()["locale_configured"] is True


def test_cloudflare_access_jwt_sso_and_header_spoofing_protection(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_key = priv_key.public_key()
    aud = "test-aud-tag"
    team = "awdball.cloudflareaccess.com"

    class FakeJWKClient:
        def get_signing_key_from_jwt(self, token: str):
            return SimpleNamespace(key=pub_key)

    monkeypatch.setattr("argos.auth._get_cf_jwks_client", lambda url: FakeJWKClient())

    db_url = f"sqlite:///{tmp_path / 'cf_sso.db'}"
    init_db(db_url)
    cfg = Settings(
        database_url=db_url,
        enable_telegram=False,
        enable_scheduler=False,
        argos_require_auth=True,
        cf_access_team_domain=team,
        cf_access_aud=aud,
        cf_access_auto_provision=True,
        cf_access_admin_emails="Zero.wrx@gmail.com,reed.fiegener@gmail.com",
    )
    app = create_app(settings=cfg, enable_background=False)

    def sign_cf_jwt(email: str, *, audience: str = aud, exp_delta_min: int = 30) -> str:
        now = datetime.now(timezone.utc)
        return jwt.encode(
            {
                "aud": [audience],
                "iss": f"https://{team}",
                "email": email,
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=exp_delta_min)).timestamp()),
            },
            priv_key,
            algorithm="RS256",
        )

    with TestClient(app) as client:
        # 1. Spoofing plain Cf-Access-Authenticated-User-Email without valid JWT must fail (401)
        r_spoof = client.get(
            "/api/items",
            headers={"Cf-Access-Authenticated-User-Email": "Zero.wrx@gmail.com"},
        )
        assert r_spoof.status_code == 401

        # 2. Wrong AUD JWT must fail (401)
        bad_jwt = sign_cf_jwt("Zero.wrx@gmail.com", audience="wrong-aud")
        assert client.get("/api/items", headers={"Cf-Access-Jwt-Assertion": bad_jwt}).status_code == 401

        # 3. Valid admin JWT resolves directly to seeded admin user 'reed'
        admin_jwt = sign_cf_jwt("Zero.wrx@gmail.com")
        me_admin = client.get("/api/auth/me", headers={"Cf-Access-Jwt-Assertion": admin_jwt}).json()
        assert me_admin["authenticated"] is True
        assert me_admin["auth_method"] == "cf_access"
        assert me_admin["user"]["username"] == "reed"
        assert me_admin["user"]["is_admin"] is True
        assert me_admin["user"]["email"] == "zero.wrx@gmail.com"

        # 4. Valid friend JWT auto-provisions an isolated member account with locale_configured=False
        friend_jwt = sign_cf_jwt("alex.taylor@example.com")
        me_friend = client.get("/api/auth/me", headers={"Cf-Access-Jwt-Assertion": friend_jwt}).json()
        assert me_friend["authenticated"] is True
        assert me_friend["user"]["is_admin"] is False
        assert me_friend["user"]["email"] == "alex.taylor@example.com"
        assert me_friend["user"]["locale_configured"] is False

        # 5. Invite flow with verified CF JWT allows passwordless onboarding + binds email
        inv = client.post(
            "/api/invites",
            headers={"Cf-Access-Jwt-Assertion": admin_jwt},
            json={"label": "Jordan"},
        ).json()
        jordan_jwt = sign_cf_jwt("jordan@example.com")
        prev = client.get(
            f"/api/invites/{inv['raw_token']}",
            headers={"Cf-Access-Jwt-Assertion": jordan_jwt},
        ).json()
        assert prev["sso_email"] == "jordan@example.com"

        acc = client.post(
            f"/api/invites/{inv['raw_token']}/accept",
            headers={"Cf-Access-Jwt-Assertion": jordan_jwt},
            json={
                "username": "jordan",
                "display_name": "Jordan",
                "password": "",
                "home_postal": "78701",
                "home_city": "Austin, TX",
            },
        )
        assert acc.status_code == 200
        assert acc.json()["user"]["email"] == "jordan@example.com"
        assert acc.json()["user"]["locale_configured"] is True


def test_invite_syncs_email_to_cloudflare_policy(tmp_path, monkeypatch):
    synced_calls = []

    async def fake_sync(email: str, settings):
        synced_calls.append(email)
        return {"synced": True, "already_present": False, "email": email, "total_emails": 3}

    async def fake_list(settings):
        return {"configured": True, "policy_name": "Allow Argos Users", "emails": ["Zero.wrx@gmail.com", *synced_calls]}

    monkeypatch.setattr("argos.api.sync_cf_access_allow_email", fake_sync)
    monkeypatch.setattr("argos.api.list_cf_access_allow_emails", fake_list)

    app, _cfg = _make_auth_client(tmp_path)
    with TestClient(app) as client:
        with get_session() as s:
            reed_tok = s.query(User).filter_by(username="reed").one().api_token

        r = client.post(
            "/api/invites",
            headers={"Authorization": f"Bearer {reed_tok}"},
            json={"invited_email": "Friend@Example.com", "label": "Friend"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["invited_email"] == "friend@example.com"
        assert body["cf_access_synced"] is True
        assert synced_calls == ["friend@example.com"]

        r_list = client.get(
            "/api/cloudflare/allow-emails",
            headers={"Authorization": f"Bearer {reed_tok}"},
        )
        assert r_list.status_code == 200
        assert "friend@example.com" in r_list.json()["emails"]


def test_self_serve_worker_invite_mints_hmac_url_and_revokes(tmp_path, monkeypatch):
    revoked_jtis = []

    async def fake_revoke(jti: str, settings):
        revoked_jtis.append(jti)
        return True

    monkeypatch.setattr("argos.api.revoke_worker_invite", fake_revoke)

    app, cfg = _make_auth_client(tmp_path)
    cfg.cf_invite_worker_url = "https://invite.awdball.com"
    cfg.cf_invite_hmac_secret = "super-secret-hmac-key"

    with TestClient(app) as client:
        with get_session() as s:
            reed_tok = s.query(User).filter_by(username="reed").one().api_token

        r = client.post(
            "/api/invites",
            headers={"Authorization": f"Bearer {reed_tok}"},
            json={"label": "Matt"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["invited_email"] is None
        assert body["invite_mode"] == "worker_edge"
        assert body["invite_url"].startswith("https://invite.awdball.com/?t=")

        token = body["invite_url"].split("?t=", 1)[1]
        payload_b64, sig_b64 = token.split(".", 1)
        import base64, hashlib, hmac, json

        expected_sig = hmac.new(
            cfg.cf_invite_hmac_secret.encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        assert base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=") == sig_b64
        padded = payload_b64 + "==="[: (4 - len(payload_b64) % 4) % 4]
        claims = json.loads(base64.urlsafe_b64decode(padded))
        assert claims["l"] == "Matt"
        assert claims["m"] == 1
        assert len(claims["j"]) == 16

        del_r = client.delete(
            f"/api/invites/{body['id']}",
            headers={"Authorization": f"Bearer {reed_tok}"},
        )
        assert del_r.status_code == 200
        assert del_r.json()["worker_revoked"] is True
        assert revoked_jtis == [claims["j"]]


def test_admin_cleanup_invites_users_cf_emails_and_autoprune(tmp_path, monkeypatch):
    from datetime import timedelta
    from argos.auth import prune_inactive_invites
    from argos.models import utcnow
    from argos.models import InviteLink, WatchItem

    removed_cf = []

    async def fake_sync(email: str, settings):
        return {"synced": True, "already_present": False, "email": email, "total_emails": 2}

    async def fake_remove(email: str, settings):
        removed_cf.append(email)
        return {"removed": True, "already_absent": False, "email": email}

    async def fake_list(settings):
        return {
            "configured": True,
            "policy_name": "Allow Argos Users",
            "emails": ["zero.wrx@gmail.com", "temp@example.com"],
        }

    monkeypatch.setattr("argos.api.sync_cf_access_allow_email", fake_sync)
    monkeypatch.setattr("argos.api.remove_cf_access_allow_email", fake_remove)
    monkeypatch.setattr("argos.api.list_cf_access_allow_emails", fake_list)

    app, cfg = _make_auth_client(tmp_path)
    cfg.cf_access_admin_emails = "zero.wrx@gmail.com"
    with TestClient(app) as client:
        with get_session() as s:
            reed = s.query(User).filter_by(username="reed").one()
            reed.email = "zero.wrx@gmail.com"
            reed_tok = reed.api_token
            test_u = User(
                username="testacct",
                email="temp@example.com",
                display_name="Test Acct",
                password_hash="",
                api_token="argos_testacct_tok",
                is_admin=False,
            )
            s.add(test_u)
            s.flush()
            w = WatchItem(
                user_id=test_u.id,
                name="Test Watch",
                raw_request="test watch",
                category="electronics",
            )
            s.add(w)
            s.flush()
            test_uid = test_u.id
            test_wid = w.id

        # 1. Cannot remove protected admin email or delete admin account
        assert client.delete(
            "/api/cloudflare/allow-email?email=zero.wrx@gmail.com",
            headers={"Authorization": f"Bearer {reed_tok}"},
        ).status_code == 400
        assert client.delete(
            "/api/users/1",
            headers={"Authorization": f"Bearer {reed_tok}"},
        ).status_code == 400

        # 2. Removing non-admin email from Cloudflare works
        assert client.delete(
            "/api/cloudflare/allow-email?email=temp@example.com",
            headers={"Authorization": f"Bearer {reed_tok}"},
        ).status_code == 200
        assert "temp@example.com" in removed_cf

        # 3. Revoking pre-synced unused invite cleans CF email, and cleanup endpoint deletes inactive rows
        inv = client.post(
            "/api/invites",
            headers={"Authorization": f"Bearer {reed_tok}"},
            json={"invited_email": "unused@example.com", "label": "Unused"},
        ).json()
        rev = client.delete(
            f"/api/invites/{inv['id']}",
            headers={"Authorization": f"Bearer {reed_tok}"},
        )
        assert rev.status_code == 200
        assert rev.json()["cf_access_removed"] is True
        assert "unused@example.com" in removed_cf

        cln = client.delete(
            "/api/invites/cleanup",
            headers={"Authorization": f"Bearer {reed_tok}"},
        )
        assert cln.status_code == 200
        assert cln.json()["deleted"] == 1

        # 4. Auto-prune deletes old revoked invites while keeping active invites
        with get_session() as s:
            old_inv = InviteLink(
                token_hash="old_hash_12345678",
                label="Old",
                revoked_at=utcnow() - timedelta(days=20),
                expires_at=utcnow() - timedelta(days=13),
            )
            fresh_inv = InviteLink(
                token_hash="fresh_hash_123456",
                label="Fresh",
                expires_at=utcnow() + timedelta(days=5),
            )
            s.add_all([old_inv, fresh_inv])
            s.flush()
            pruned = prune_inactive_invites(s, older_than_days=14)
            assert pruned == 1
            remaining_labels = [r.label for r in s.query(InviteLink).all()]
            assert remaining_labels == ["Fresh"]

        # 5. Deleting test user removes user + owned WatchItem and revokes CF email
        removed_cf.clear()
        del_u = client.delete(
            f"/api/users/{test_uid}",
            headers={"Authorization": f"Bearer {reed_tok}"},
        )
        assert del_u.status_code == 200
        assert del_u.json()["deleted_watches"] == 1
        assert del_u.json()["cf_access_removed"] is True
        assert removed_cf == ["temp@example.com"]
        with get_session() as s:
            assert s.get(User, test_uid) is None
            assert s.get(WatchItem, test_wid) is None


@pytest.mark.asyncio
async def test_pushover_dispatch_and_test_notification_endpoint(tmp_path, monkeypatch):
    from argos.models import Listing, WatchItem
    from argos.notifier import build_alert_dispatcher

    po_sent = []
    tg_sent = []

    async def fake_po(**kwargs):
        po_sent.append(kwargs)
        return {"status": 1}

    async def fake_tg(bot_token, chat_id, text):
        tg_sent.append((bot_token, chat_id, text))
        return {"ok": True}

    monkeypatch.setattr("argos.notifier.send_pushover_message", fake_po)
    monkeypatch.setattr("argos.api.send_pushover_message", fake_po)
    monkeypatch.setattr("argos.api.send_telegram_text", fake_tg)

    app, cfg = _make_auth_client(tmp_path)
    cfg.pushover_app_token = "server_app_tok"
    cfg.telegram_bot_token = "tg_bot_tok"

    with TestClient(app) as client:
        with get_session() as s:
            reed = s.query(User).filter_by(username="reed").one()
            reed_tok = reed.api_token
            reed_id = reed.id

        # Configure Pushover & Telegram via PATCH
        p = client.patch(
            f"/api/users/{reed_id}",
            headers={"Authorization": f"Bearer {reed_tok}"},
            json={
                "pushover_user_key": "uQiRzpo4DXghDmr9QzzfQu27cmVRsG",
                "pushover_device": "iphone",
                "telegram_chat_id": 987654321,
            },
        )
        assert p.status_code == 200
        assert p.json()["pushover_user_key"] == "uQiRzpo4DXghDmr9QzzfQu27cmVRsG"

        # Test endpoints
        assert client.post(
            "/api/notifications/test",
            headers={"Authorization": f"Bearer {reed_tok}"},
            json={"channel": "pushover"},
        ).status_code == 200
        assert client.post(
            "/api/notifications/test",
            headers={"Authorization": f"Bearer {reed_tok}"},
            json={"channel": "telegram"},
        ).status_code == 200
        assert len(po_sent) == 1 and po_sent[0]["device"] == "iphone"
        assert len(tg_sent) == 1 and tg_sent[0][1] == 987654321

        # Dispatcher sends Pushover alert on real listing match
        with get_session() as s:
            item = WatchItem(
                user_id=reed_id,
                name="Mac Mini M4",
                raw_request="mac mini m4",
                category="electronics",
                retail_baseline_usd=599.0,
            )
            s.add(item)
            s.flush()
            lst = Listing(
                watch_item_id=item.id,
                provider="craigslist",
                external_id="cl-po-1",
                url="https://example.com/item",
                title="Apple Mac Mini M4 Mint",
                price_usd=420.0,
                shipping_usd=0.0,
                landed_cost_usd=420.0,
                condition="used",
                deal_score=92.0,
                deal_reason="Below target",
            )
            s.add(lst)
            s.flush()
            wid, lid = item.id, lst.id

    po_sent.clear()
    dispatcher = build_alert_dispatcher(cfg, bot=None)
    await dispatcher(wid, lid, "new_deal")
    assert len(po_sent) == 1
    assert po_sent[0]["app_token"] == "server_app_tok"
    assert "Mac Mini M4" in po_sent[0]["title"]
    assert "$420.00" in po_sent[0]["message"]


@pytest.mark.asyncio
async def test_locale_metro_resolution_alert_isolation_and_proart_spark_matching(tmp_path, monkeypatch):
    from argos.geo import suggest_market_slug
    from argos.inductor import _enforce_request_variant_guards
    from argos.models import Listing, WatchItem
    from argos.providers.base import RawListing
    from argos.scoring import evaluate_listing
    from argos.telegram_bot import ArgosTelegramBot

    assert suggest_market_slug("Oviedo", lat=28.6607, lon=-81.1134) == "orlando"
    from argos.geo import haversine_miles, resolve_city_state_coords
    mc = await resolve_city_state_coords("McKinney, TX")
    assert mc is not None
    assert haversine_miles(28.6607, -81.1134, mc[0], mc[1]) > 800.0

    plan = {"required_tokens": ["proart", "p14", "h7407"], "negative_keywords": ["p16"]}
    _enforce_request_variant_guards("Asus ProArt P14 RTX Spark 128GB", "ASUS ProArt P14", plan)
    assert "rtx spark|n1x" in plan["required_tokens"]
    assert "h7407" not in plan["required_tokens"]
    assert "ryzen" in plan["negative_keywords"]
    assert "intel" in plan["negative_keywords"]
    assert "64gb" in plan["negative_keywords"]

    item = WatchItem(
        id=99,
        name="ASUS ProArt P14",
        raw_request="Asus ProArt P14 RTX Spark 128GB",
        category="electronics",
        required_tokens=plan["required_tokens"],
        negative_keywords=plan["negative_keywords"],
        new_deal_target_usd=6500.0,
        used_deal_target_usd=5000.0,
        radius_miles=60,
    )
    cfg = Settings(database_url=f"sqlite:///{tmp_path / 'match.db'}", home_postal="32766")

    bb_spark = RawListing(
        provider="bestbuy_browser",
        external_id="JJGHGSZW7G",
        url="https://www.bestbuy.com/product/asus-proart-p14-14-3k-oled-touchscreen-laptop-nvidia-rtx-spark-n1x-20-core-2026-128gb-memory-1tb-storage-neo-white/JJGHGSZW7G",
        title="Creator pro PC",
        price_usd=6499.99,
        condition="new",
        market_type="retail",
    )
    assert evaluate_listing(bb_spark, item, cfg).passed is True

    x86_proart = RawListing(
        provider="bestbuy_browser",
        external_id="X86PROART",
        url="https://www.bestbuy.com/product/asus-proart-p14-14-3k-oled-amd-ryzen-ai-9-hx-370-64gb-memory/SKU1",
        title='ASUS ProArt P14 14" OLED AMD Ryzen AI 9 HX 370 64GB',
        price_usd=2299.99,
        condition="new",
        market_type="retail",
    )
    ev_x86 = evaluate_listing(x86_proart, item, cfg)
    assert ev_x86.passed is False
    assert ev_x86.reason.startswith("negative_keyword:")

    app, auth_cfg = _make_auth_client(tmp_path)
    auth_cfg.telegram_bot_token = "fake-bot-tok"
    auth_cfg.telegram_chat_id = 8840608868
    auth_cfg.enable_telegram = True

    with TestClient(app) as client:
        with get_session() as s:
            noloc = User(
                username="oviedouser",
                email="oviedo@example.com",
                display_name="Oviedo User",
                password_hash="",
                api_token="argos_oviedo_tok",
                is_admin=False,
                locale_configured=False,
                home_postal="",
                telegram_chat_id=None,
            )
            s.add(noloc)
            s.flush()
            noloc_id = noloc.id
            noloc_tok = noloc.api_token

        r_block = client.post(
            "/api/items/induct",
            headers={"Authorization": f"Bearer {noloc_tok}"},
            json={"raw_request": "RTX 3060 12GB", "async_research": True},
        )
        assert r_block.status_code == 400

        with get_session() as s:
            w = WatchItem(user_id=noloc_id, name="RTX 3060 12GB", raw_request="RTX 3060 12GB", category="electronics")
            s.add(w)
            s.flush()
            lst = Listing(
                watch_item_id=w.id,
                provider="facebook_browser",
                external_id="fb-1",
                url="https://www.facebook.com/marketplace/item/1/",
                title="RTX 3060 12GB",
                price_usd=250.0,
                landed_cost_usd=250.0,
                condition="used",
                deal_score=80.0,
                deal_reason="test",
            )
            s.add(lst)
            s.flush()
            wid, lid = w.id, lst.id

        bot = ArgosTelegramBot(auth_cfg)
        sent_chats = []

        async def fake_send_safe(text, reply_markup=None, attempts=3, chat_id=None, fallback_to_default=True):
            if chat_id is None and not fallback_to_default:
                return None
            sent_chats.append(chat_id or auth_cfg.telegram_chat_id)
            return 123

        monkeypatch.setattr(bot, "_send_safe", fake_send_safe)
        assert await bot.send_deal_alert(wid, lid, "new_deal") is None
        assert sent_chats == []


def test_public_edge_wishlist_snapshot_sanitization_rotation_and_edge_claims(tmp_path, monkeypatch):
    from argos.models import WatchItem

    snapshots = {}
    deleted_tokens = []
    edge_claims = {}

    async def fake_put_sync(user_id: int, settings):
        from argos.wishlist_edge import build_public_wishlist_snapshot
        with get_session() as s:
            u = s.get(User, user_id)
            snap = build_public_wishlist_snapshot(s, u)
            snapshots[u.public_wishlist_token] = snap
        return True

    async def fake_delete(token: str, settings):
        deleted_tokens.append(token)
        snapshots.pop(token, None)
        return True

    async def fake_fetch_claims(token: str, settings):
        return set(edge_claims.get(token, set()))

    monkeypatch.setattr("argos.api.sync_public_wishlist_for_user", fake_put_sync)
    monkeypatch.setattr("argos.api.delete_public_wishlist_snapshot", fake_delete)
    monkeypatch.setattr("argos.api.fetch_edge_claims", fake_fetch_claims)

    app, cfg = _make_auth_client(tmp_path)
    cfg.cf_wishlist_worker_url = "https://argos-wishlists.awdball.workers.dev"
    cfg.cf_wishlist_push_secret = "wl-secret"

    with TestClient(app) as client:
        with get_session() as s:
            reed = s.query(User).filter_by(username="reed").one()
            reed.home_postal = "76227"
            reed.home_city = "Aubrey, TX"
            reed.email = "zero.wrx@gmail.com"
            reed_tok = reed.api_token
            friend = User(
                username="friend",
                display_name="Friend",
                api_token="tok_friend_wl",
                locale_configured=True,
            )
            s.add(friend)
            s.flush()
            pub_item = WatchItem(
                user_id=reed.id,
                name="Public Gift",
                raw_request="public gift",
                category="tools",
                retail_baseline_usd=150.0,
                new_deal_target_usd=120.0,
                is_wishlisted=True,
                wishlist_visibility="all_users",
                wishlist_notes="Size Large",
                image_url="https://example.com/img.jpg",
            )
            priv_item = WatchItem(
                user_id=reed.id,
                name="Circle Only Gift",
                raw_request="circle gift",
                category="tools",
                is_wishlisted=True,
                wishlist_visibility="circle",
            )
            s.add_all([pub_item, priv_item])
            s.flush()
            pub_id = pub_item.id

        # 1. Enable public share -> sanitized snapshot excludes Circle/Private & PII
        r_en = client.post(
            "/api/wishlists/public-share",
            headers={"Authorization": f"Bearer {reed_tok}"},
            json={"enabled": True, "allow_claim": True},
        )
        assert r_en.status_code == 200
        tok1 = r_en.json()["share_token"]
        assert tok1.startswith("wl_")
        assert r_en.json()["share_url"] == f"https://argos-wishlists.awdball.workers.dev/?s={tok1}"

        snap = snapshots[tok1]
        assert "Reed" in snap["owner_name"]
        assert "76227" not in str(snap)
        assert "zero.wrx@gmail.com" not in str(snap)
        assert [i["name"] for i in snap["items"]] == ["Public Gift"]
        assert snap["items"][0]["wishlist_notes"] == "Size Large"

        # 2. Simulate anonymous claim on Cloudflare edge:
        #    - Owner (Reed) NEVER sees claim on 'mine' (anti-spoiler)
        #    - Logged-in Friend DOES see 'Already claimed anonymously' on 'shared'
        edge_claims[tok1] = {pub_id}
        wl_reed = client.get("/api/wishlists", headers={"Authorization": f"Bearer {reed_tok}"}).json()
        assert all("claim" not in it or it.get("claim") is None for it in wl_reed["mine"])

        wl_friend = client.get("/api/wishlists", headers={"Authorization": "Bearer tok_friend_wl"}).json()
        shared_items = wl_friend["shared"][0]["items"]
        assert shared_items[0]["claim"]["is_claimed"] is True

        # 3. Rotate revokes old token and creates a new token
        r_rot = client.post(
            "/api/wishlists/public-share",
            headers={"Authorization": f"Bearer {reed_tok}"},
            json={"enabled": True, "rotate": True},
        )
        assert r_rot.status_code == 200
        tok2 = r_rot.json()["share_token"]
        assert tok2 != tok1
        assert tok1 in deleted_tokens
        assert tok2 in snapshots

        # 4. Disable deletes snapshot cleanly
        r_dis = client.post(
            "/api/wishlists/public-share",
            headers={"Authorization": f"Bearer {reed_tok}"},
            json={"enabled": False},
        )
        assert r_dis.status_code == 200
        assert r_dis.json()["enabled"] is False
        assert tok2 in deleted_tokens


def test_public_edge_wishlist_ignores_rejected_and_expired_retail_junk(tmp_path):
    from argos.models import Listing, PriceBenchmark, WatchItem
    from argos.wishlist_edge import build_public_wishlist_snapshot

    db_url = f"sqlite:///{tmp_path / 'wl_filter.db'}"
    init_db(db_url)
    with get_session() as s:
        reed = s.query(User).filter_by(username="reed").one()
        reed.public_wishlist_token = "wl_filter_tok"

        item_rad = WatchItem(
            user_id=reed.id,
            name="DeWitts Dual SPAL Fan",
            raw_request="DeWitts Dual SPAL Fan",
            retail_baseline_usd=680.0,
            new_deal_target_usd=520.0,
            is_wishlisted=True,
            wishlist_visibility="all_users",
            status="active",
        )
        item_reg = WatchItem(
            user_id=reed.id,
            name="Aeromotive 13301",
            raw_request="Aeromotive 13301",
            retail_baseline_usd=243.0,
            new_deal_target_usd=175.0,
            is_wishlisted=True,
            wishlist_visibility="all_users",
            status="active",
        )
        s.add_all([item_rad, item_reg])
        s.flush()

        s.add_all([
            Listing(
                watch_item_id=item_rad.id,
                provider="bestbuy_browser",
                external_id="bb-junk",
                url="https://www.bestbuy.com/product/subwoofer",
                title="Passive Radiator Subwoofer",
                price_usd=69.99,
                landed_cost_usd=69.99,
                condition="new",
                deal_reason="missing_required_token",
                state="ignored",
            ),
            Listing(
                watch_item_id=item_rad.id,
                provider="universal_retail",
                external_id="amoretti-junk",
                url="https://amoretti.com/products/orange-cream",
                title="Orange Cream Flavoring",
                price_usd=16.35,
                landed_cost_usd=16.35,
                condition="new",
                deal_reason="ai_rejected:unrelated food flavoring",
                state="ignored",
            ),
            Listing(
                watch_item_id=item_rad.id,
                provider="universal_retail",
                external_id="expired-fan",
                url="https://www.dewitts.com/products/expired-kit",
                title="Expired Kit",
                price_usd=499.0,
                landed_cost_usd=499.0,
                condition="new",
                deal_reason="ok",
                state="quiesced_expired",
            ),
            Listing(
                watch_item_id=item_rad.id,
                provider="universal_retail",
                external_id="dewitts-valid",
                url="https://www.dewitts.com/products/1967-1970-mustang-dual-12-fan-kit",
                title="DeWitts Dual 12-inch SPAL Fan Kit",
                price_usd=635.99,
                landed_cost_usd=635.99,
                condition="new",
                location_text="DeWitts (Official)",
                deal_reason="above_target:$635.99>$520.00",
                state="ignored",
            ),
            Listing(
                watch_item_id=item_reg.id,
                provider="bestbuy_browser",
                external_id="bb-junk-reg",
                url="https://www.bestbuy.com/product/harness",
                title="Radio Harness",
                price_usd=12.49,
                landed_cost_usd=12.49,
                condition="new",
                deal_reason="missing_required_token",
                state="ignored",
            ),
            PriceBenchmark(
                watch_item_id=item_reg.id,
                source="speedwaymotors.com",
                market_type="new",
                price_usd=218.91,
                url="https://www.speedwaymotors.com/Aeromotive-13301.html",
                title="Aeromotive 13301",
            ),
        ])
        s.flush()
        snap = build_public_wishlist_snapshot(s, reed)

    by_name = {it["name"]: it for it in snap["items"]}
    assert by_name["DeWitts Dual SPAL Fan"]["buy_url"] == "https://www.dewitts.com/products/1967-1970-mustang-dual-12-fan-kit"
    assert by_name["DeWitts Dual SPAL Fan"]["current_price_usd"] == 635.99
    assert by_name["Aeromotive 13301"]["buy_url"] == "https://www.speedwaymotors.com/Aeromotive-13301.html"
    assert by_name["Aeromotive 13301"]["current_price_usd"] == 218.91
