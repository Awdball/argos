"""Tests for secret per-recipient GiftLists and Cloudflare snapshot isolation."""

import pytest
from fastapi.testclient import TestClient

from argos.api import create_app
from argos.companion import build_wishlist_payload
from argos.config import Settings
from argos.db import get_session, init_db
from argos.models import GiftList, User, WatchItem
from argos.wishlist_edge import build_gift_list_snapshot, build_public_wishlist_snapshot


@pytest.fixture
def client(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'test_gift_lists.db'}"
    cfg = Settings(
        database_url=db_url,
        argos_require_auth=False,
        cf_wishlist_worker_url="https://argos-wishlists.awdball.workers.dev",
    )
    init_db(db_url)
    app = create_app(settings=cfg, enable_background=False)
    with TestClient(app) as tc:
        yield tc, cfg


def test_gift_list_crud_and_secret_isolation(client):
    tc, cfg = client

    # Create a secret gift list for Leo
    res = tc.post(
        "/api/gift-lists",
        json={"name": "Leo's Birthday", "recipient_name": "Leo", "allow_claim": True},
    )
    assert res.status_code == 200
    gl = res.json()
    assert gl["name"] == "Leo's Birthday"
    assert gl["recipient_name"] == "Leo"
    assert gl["share_url"].startswith("https://argos-wishlists.awdball.workers.dev/?s=")

    # Seed two watches: one personal wishlisted, one assigned to Leo's gift list
    with get_session() as session:
        owner = session.query(User).first()
        owner.public_wishlist_token = "owner-tok-1"
        personal = WatchItem(
            user_id=owner.id,
            name="Personal Coffee Grinder",
            raw_request="Personal Coffee Grinder",
            is_wishlisted=True,
            wishlist_visibility="all_users",
            status="active",
        )
        kid_gift = WatchItem(
            user_id=owner.id,
            name="Lego Art Love 21214",
            raw_request="Lego Art Love 21214",
            is_wishlisted=True,
            wishlist_visibility="all_users",
            status="active",
        )
        session.add_all([personal, kid_gift])
        session.flush()
        personal_id = personal.id
        kid_gift_id = kid_gift.id

    # Assign kid_gift to Leo's gift list via PATCH
    patch_res = tc.patch(f"/api/items/{kid_gift_id}", json={"gift_list_id": gl["id"]})
    assert patch_res.status_code == 200
    assert patch_res.json()["gift_list_id"] == gl["id"]

    # Verify personal public snapshot excludes kid_gift, and Leo's snapshot includes ONLY kid_gift
    with get_session() as session:
        owner = session.query(User).first()
        gl_row = session.get(GiftList, gl["id"])
        personal_snap = build_public_wishlist_snapshot(session, owner)
        assert [i["id"] for i in personal_snap["items"]] == [personal_id]

        kid_snap = build_gift_list_snapshot(session, gl_row)
        assert kid_snap["owner_name"] == "Leo"
        assert kid_snap["share_token"] == gl["public_token"]
        assert [i["id"] for i in kid_snap["items"]] == [kid_gift_id]

        wl_payload = build_wishlist_payload(session, cfg, viewer_user_id=owner.id)
        assert [i["id"] for i in wl_payload["mine"]] == [personal_id]
        assert len(wl_payload["gift_lists"]) == 1
        assert [i["id"] for i in wl_payload["gift_lists"][0]["items"]] == [kid_gift_id]

    # Verify dashboard includes gift_lists and gift_recipient_name
    dash = tc.get("/api/dashboard").json()
    assert len(dash["gift_lists"]) == 1
    kid_card = next(i for i in dash["items"] if i["id"] == kid_gift_id)
    assert kid_card["gift_recipient_name"] == "Leo"

    # Regenerate token and delete list
    rot = tc.patch(f"/api/gift-lists/{gl['id']}", json={"regenerate_token": True})
    assert rot.status_code == 200
    assert rot.json()["public_token"] != gl["public_token"]

    del_res = tc.delete(f"/api/gift-lists/{gl['id']}")
    assert del_res.status_code == 200
    assert tc.get("/api/gift-lists").json() == []


def test_unified_and_multi_recipient_gift_lists(client):
    tc, cfg = client

    ethan = tc.post(
        "/api/gift-lists",
        json={"name": "Ethan's List", "recipient_name": "Ethan"},
    ).json()
    drake = tc.post(
        "/api/gift-lists",
        json={"name": "Drake's List", "recipient_name": "Drake"},
    ).json()
    unified = tc.post(
        "/api/gift-lists",
        json={"name": "Boys Unified", "recipient_name": "Ethan & Drake", "is_unified": True},
    ).json()
    assert unified["is_unified"] is True

    with get_session() as session:
        owner = session.query(User).first()
        item_e = WatchItem(user_id=owner.id, name="Ethan Bike", raw_request="Ethan Bike", status="active")
        item_both = WatchItem(
            user_id=owner.id,
            name="Shared Board Game",
            raw_request="Shared Board Game",
            wishlist_notes="Family favorite",
            status="active",
        )
        session.add_all([item_e, item_both])
        session.flush()
        eid, bid = item_e.id, item_both.id

    assert tc.patch(f"/api/items/{eid}", json={"gift_list_ids": [ethan["id"]]}).status_code == 200
    assert (
        tc.patch(f"/api/items/{bid}", json={"gift_list_ids": [ethan["id"], drake["id"]]}).status_code
        == 200
    )

    with get_session() as session:
        gl_e = session.get(GiftList, ethan["id"])
        gl_d = session.get(GiftList, drake["id"])
        gl_u = session.get(GiftList, unified["id"])

        snap_e = build_gift_list_snapshot(session, gl_e)
        snap_d = build_gift_list_snapshot(session, gl_d)
        snap_u = build_gift_list_snapshot(session, gl_u)

        assert {i["id"] for i in snap_e["items"]} == {eid, bid}
        assert {i["id"] for i in snap_d["items"]} == {bid}
        assert {i["id"] for i in snap_u["items"]} == {eid, bid}

        both_entry = next(i for i in snap_u["items"] if i["id"] == bid)
        assert both_entry["recipients"] == ["Ethan", "Drake"]
        assert both_entry["wishlist_notes"] == "Family favorite"

        owner = session.query(User).first()
        wl = build_wishlist_payload(session, cfg, viewer_user_id=owner.id)
        uni_payload = next(g for g in wl["gift_lists"] if g["id"] == unified["id"])
        assert {i["id"] for i in uni_payload["items"]} == {eid, bid}


def test_gift_list_collaborator_spouse_access(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'test_collab.db'}"
    cfg = Settings(
        database_url=db_url,
        argos_require_auth=True,
        cf_wishlist_worker_url="https://argos-wishlists.awdball.workers.dev",
    )
    init_db(db_url)
    with get_session() as session:
        owner = session.query(User).first()
        wife = User(
            username="wife",
            display_name="Wife",
            password_hash="",
            api_token="argos_wife_token_123",
            is_admin=False,
        )
        stranger = User(
            username="stranger",
            display_name="Stranger",
            password_hash="",
            api_token="argos_stranger_token_456",
            is_admin=False,
        )
        session.add_all([wife, stranger])
        session.flush()
        owner_hdr = {"Authorization": f"Bearer {owner.api_token}"}
        wife_hdr = {"Authorization": f"Bearer {wife.api_token}"}
        stranger_hdr = {"Authorization": f"Bearer {stranger.api_token}"}
        wife_id = wife.id

        wife_watch = WatchItem(
            user_id=wife.id,
            name="Kids Headphones",
            raw_request="Kids Headphones",
            status="active",
        )
        session.add(wife_watch)
        session.flush()
        wife_watch_id = wife_watch.id

    app = create_app(settings=cfg, enable_background=False)
    with TestClient(app) as tc:
        gl = tc.post(
            "/api/gift-lists",
            headers=owner_hdr,
            json={"name": "Ethan", "recipient_name": "Ethan"},
        ).json()

        # Stranger cannot see it
        assert tc.get("/api/gift-lists", headers=stranger_hdr).json() == []

        # Owner grants Wife co-manager access
        patched = tc.patch(
            f"/api/gift-lists/{gl['id']}",
            headers=owner_hdr,
            json={"collaborator_user_ids": [wife_id]},
        )
        assert patched.status_code == 200
        assert patched.json()["collaborator_user_ids"] == [wife_id]

        # Wife now sees the list with is_owner=False and can flag her watch onto Ethan's list
        wife_lists = tc.get("/api/gift-lists", headers=wife_hdr).json()
        assert len(wife_lists) == 1
        assert wife_lists[0]["is_owner"] is False

        assign = tc.patch(
            f"/api/items/{wife_watch_id}",
            headers=wife_hdr,
            json={"gift_list_ids": [gl["id"]]},
        )
        assert assign.status_code == 200
        assert assign.json()["gift_list_ids"] == [gl["id"]]

        # Wife sees the item under her Gift Lists tab
        wife_wl = tc.get("/api/wishlists", headers=wife_hdr).json()
        assert len(wife_wl["gift_lists"]) == 1
        assert [i["id"] for i in wife_wl["gift_lists"][0]["items"]] == [wife_watch_id]

        # Stranger still cannot assign to Ethan's list
        bad_assign = tc.patch(
            f"/api/items/{wife_watch_id}",
            headers=stranger_hdr,
            json={"gift_list_ids": [gl["id"]]},
        )
        assert bad_assign.status_code in (400, 403)


def test_wishlist_only_529_fund_link_skips_research(client):
    tc, _cfg = client
    ethan = tc.post(
        "/api/gift-lists",
        json={"name": "Ethan's List", "recipient_name": "Ethan"},
    ).json()

    res = tc.post(
        "/api/items/induct",
        json={
            "raw_request": "Ethan's 529 College Fund",
            "custom_name": "Ethan's 529 College Fund",
            "watch_mode": "wishlist_only",
            "pinned_url": "https://www.ugift529.com/read/example-code",
            "wishlist_notes": "Any contribution toward college savings!",
            "gift_list_ids": [ethan["id"]],
        },
    )
    assert res.status_code == 200
    created = res.json()
    assert created["watch_mode"] == "wishlist_only"
    assert created["research_status"] == "ready"
    assert created["active_providers"] == []
    assert created["gift_list_ids"] == [ethan["id"]]

    with get_session() as session:
        gl = session.get(GiftList, ethan["id"])
        snap = build_gift_list_snapshot(session, gl)
        assert len(snap["items"]) == 1
        assert snap["items"][0]["watch_mode"] == "wishlist_only"
        assert snap["items"][0]["buy_url"] == "https://www.ugift529.com/read/example-code"
        assert snap["items"][0]["wishlist_notes"] == "Any contribution toward college savings!"

    from argos.wishlist_edge import _friendly_retailer_name

    assert _friendly_retailer_name("https://go.fidelity.com/abc", "", {}) == "Fidelity"
    assert _friendly_retailer_name("https://www.target.com/p/123", "", {}) == "Target"

