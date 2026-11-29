"""Tests for bulk /api/items/reinduct-all endpoint."""

from fastapi.testclient import TestClient

from argos.api import create_app
from argos.config import Settings
from argos.db import get_session, init_db
from argos.models import WatchItem


def test_reinduct_all_refreshes_active_watches_only(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'reinduct_all.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    with get_session() as session:
        session.add(WatchItem(name="Item A", raw_request="Item A", status="active"))
        session.add(WatchItem(name="Item B", raw_request="Item B", status="active"))
        session.add(WatchItem(name="Item C", raw_request="Item C", status="paused"))

    called_ids = []

    async def fake_reinduct(iid, cfg):
        called_ids.append(iid)
        return {"id": iid, "name": f"Refreshed {iid}"}

    monkeypatch.setattr("argos.api.reinduct_item", fake_reinduct)
    client = TestClient(create_app(settings))
    resp = client.post("/api/items/reinduct-all")
    assert resp.status_code == 200
    body = resp.json()
    assert body["refreshed_count"] == 2
    assert body["error_count"] == 0
    assert len(called_ids) == 2
