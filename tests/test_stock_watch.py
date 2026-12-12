"""Tests for direct product-page In-Stock Watch parsing, alerting, and lifecycle."""

import pytest
from fastapi.testclient import TestClient

from argos.api import create_app
from argos.config import Settings
from argos.db import get_session, init_db
from argos.models import Listing, WatchItem
from argos.providers.stock_page import StockPageStatus, parse_stock_page
from argos.scheduler import run_item_scan_now


_BIGCOMMERCE_OOS_HTML = """<!doctype html>
<html>
<head>
  <title>Disco Chicken .22LR 18"</title>
  <meta property="og:image" content="https://cdn11.bigcommerce.com/s-dcs1bba6bl/products/475/images/1327/DC129.jpg" />
</head>
<body>
  <div itemscope itemtype="http://schema.org/Product">
    <div class="productView">
      <h1 class="productView-title">Disco Chicken .22LR 12.5&quot;</h1>
      <span class="price price--withoutTax">$1,299.99</span>
      <meta itemprop="availability" itemtype="http://schema.org/ItemAvailability" content="http://schema.org/OutOfStock" />
      <meta itemprop="price" content="1299.99" />
      <form data-cart-item-add>
        <span>Current Stock:</span>
      </form>
    </div>
  </div>
  <section class="productCarousel">
    <article class="card">
      <a href="/other-rifle">Other Rifle</a>
      <button type="button"><span>Add to Cart</span></button>
    </article>
  </section>
  <script type="text/javascript">
    var BCData = {
      "product_attributes": {
        "price": {"without_tax": {"formatted": "$1,299.99", "value": 1299.99, "currency": "USD"}},
        "out_of_stock_message": "Out of stock",
        "in_stock_attributes": [],
        "instock": false,
        "purchasing_message": "The selected product combination is currently unavailable."
      }
    };
  </script>
</body>
</html>
"""


def test_parse_stock_page_bigcommerce_oos_ignores_related_add_to_cart():
    status = parse_stock_page(_BIGCOMMERCE_OOS_HTML, "https://gbmfg.co/disco-chicken-22lr-12-5/")
    assert status.in_stock is False
    assert status.title == 'Disco Chicken .22LR 12.5"'
    assert status.price_usd == 1299.99
    assert status.image_url == "https://cdn11.bigcommerce.com/s-dcs1bba6bl/products/475/images/1327/DC129.jpg"


def test_parse_stock_page_bigcommerce_in_stock():
    in_stock_html = _BIGCOMMERCE_OOS_HTML.replace('"instock": false', '"instock": true').replace("OutOfStock", "InStock")
    status = parse_stock_page(in_stock_html, "https://gbmfg.co/disco-chicken-22lr-12-5/")
    assert status.in_stock is True
    assert status.price_usd == 1299.99


def test_parse_stock_page_jsonld_and_woocommerce():
    jsonld_html = """
    <html><head><script type="application/ld+json">
    {"@type":"Product","name":"Test Barrel","offers":{"@type":"Offer","price":"349.00","availability":"https://schema.org/InStock"}}
    </script></head><body><h1>Test Barrel</h1></body></html>
    """
    s1 = parse_stock_page(jsonld_html, "https://example.com/p/1")
    assert s1.in_stock is True
    assert s1.price_usd == 349.00

    woo_oos = """
    <html><body><main><div class="summary entry-summary">
      <h1>Bolt Handle</h1>
      <p class="stock out-of-stock">Out of stock</p>
    </div></main></body></html>
    """
    s2 = parse_stock_page(woo_oos, "https://example.com/p/2")
    assert s2.in_stock is False


@pytest.mark.asyncio
async def test_stock_watch_lifecycle_oos_to_instock_to_oos_to_realert(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'stock_lifecycle.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False, enable_scheduler=False)

    current_state = {"in_stock": False, "price": 1299.99}

    async def fake_fetch(url: str, cfg: Settings):
        if current_state["in_stock"]:
            return (
                StockPageStatus(
                    in_stock=True,
                    reason="BigCommerce BCData instock=true",
                    title='Disco Chicken .22LR 12.5"',
                    price_usd=current_state["price"],
                    image_url="https://cdn11.bigcommerce.com/dc129.jpg",
                ),
                None,
            )
        return (
            StockPageStatus(
                in_stock=False,
                reason="BigCommerce BCData instock=false",
                title='Disco Chicken .22LR 12.5"',
                price_usd=current_state["price"],
                image_url="https://cdn11.bigcommerce.com/dc129.jpg",
            ),
            None,
        )

    async def fake_img(**kwargs):
        return {"image_url": "https://cdn11.bigcommerce.com/dc129.jpg", "image_data": b"x" * 2048, "image_mime": "image/jpeg"}

    monkeypatch.setattr("argos.inductor.fetch_stock_page", fake_fetch)
    monkeypatch.setattr("argos.inductor.fetch_product_image", fake_img)
    monkeypatch.setattr("argos.providers.stock_page.fetch_stock_page", fake_fetch)

    client = TestClient(create_app(settings, enable_background=False))
    resp = client.post(
        "/api/items/induct",
        json={
            "raw_request": "https://gbmfg.co/disco-chicken-22lr-12-5/",
            "watch_mode": "in_stock",
            "watch_url": "https://gbmfg.co/disco-chicken-22lr-12-5/",
            "auto_activate": True,
            "notify_telegram": False,
        },
    )
    assert resp.status_code == 200
    item_payload = resp.json()
    item_id = item_payload["id"]
    assert item_payload["watch_mode"] == "in_stock"
    assert item_payload["last_stock_state"] == "out_of_stock"
    assert item_payload["name"] == 'Disco Chicken .22LR 12.5"'
    assert item_payload["retail_baseline_usd"] == 1299.99

    alerts = []

    async def fake_alert_cb(wid: int, lid: int, reason: str):
        alerts.append((wid, lid, reason))
        return len(alerts) + 100

    # Pass 1: Still out of stock -> 0 alerts
    r1 = await run_item_scan_now(item_id, settings=settings, alert_cb=fake_alert_cb)
    assert r1["items_found"] == 0
    assert r1["new_alerts"] == 0

    # Pass 2: Comes IN STOCK at full MSRP ($1,299.99) -> 1 alert!
    current_state["in_stock"] = True
    r2 = await run_item_scan_now(item_id, settings=settings, alert_cb=fake_alert_cb)
    assert r2["items_found"] == 1
    assert r2["new_alerts"] == 1
    assert alerts[-1][2] == "back_in_stock"

    with get_session() as session:
        it = session.get(WatchItem, item_id)
        assert it is not None and it.last_stock_state == "in_stock"

    # Pass 3: Stays IN STOCK -> no duplicate alert
    r3 = await run_item_scan_now(item_id, settings=settings, alert_cb=fake_alert_cb)
    assert r3["items_found"] == 1
    assert r3["new_alerts"] == 0

    # Pass 4: Goes Out of Stock again -> resets listing state
    current_state["in_stock"] = False
    r4 = await run_item_scan_now(item_id, settings=settings, alert_cb=fake_alert_cb)
    assert r4["items_found"] == 0
    assert r4["new_alerts"] == 0
    with get_session() as session:
        it = session.get(WatchItem, item_id)
        lst = session.query(Listing).filter_by(watch_item_id=item_id).first()
        assert it is not None and it.last_stock_state == "out_of_stock"
        assert lst is not None and lst.state == "out_of_stock"

    # Pass 5: Restocks again -> fires fresh alert!
    current_state["in_stock"] = True
    r5 = await run_item_scan_now(item_id, settings=settings, alert_cb=fake_alert_cb)
    assert r5["items_found"] == 1
    assert r5["new_alerts"] == 1
    assert len(alerts) == 2


@pytest.mark.asyncio
async def test_stock_watch_alerts_on_restock_regardless_of_price(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'stock_any_price.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False, enable_scheduler=False)

    stock_box = {"in_stock": False, "price": 1899.99}

    async def fake_fetch(url: str, cfg: Settings):
        return (
            StockPageStatus(
                in_stock=stock_box["in_stock"],
                reason="BigCommerce BCData",
                title="Rifle",
                price_usd=stock_box["price"],
                image_url="",
            ),
            None,
        )

    monkeypatch.setattr("argos.inductor.fetch_stock_page", fake_fetch)
    monkeypatch.setattr("argos.providers.stock_page.fetch_stock_page", fake_fetch)

    client = TestClient(create_app(settings, enable_background=False))
    resp = client.post(
        "/api/items/induct",
        json={
            "raw_request": "https://gbmfg.co/disco-chicken-22lr-12-5/",
            "watch_mode": "in_stock",
            "watch_url": "https://gbmfg.co/disco-chicken-22lr-12-5/",
            "max_price_usd": None,
            "auto_activate": True,
            "notify_telegram": False,
            "fetch_image": False,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["new_deal_target_usd"] is None
    item_id = data["id"]

    alerts = []

    async def fake_alert_cb(wid: int, lid: int, reason: str):
        alerts.append(reason)
        return 1

    # Out of stock -> no alert
    r1 = await run_item_scan_now(item_id, settings=settings, alert_cb=fake_alert_cb)
    assert r1["new_alerts"] == 0

    # Comes back in stock at higher price ($1,899.99) -> alerts immediately!
    stock_box["in_stock"] = True
    r2 = await run_item_scan_now(item_id, settings=settings, alert_cb=fake_alert_cb)
    assert r2["new_alerts"] == 1
    assert alerts == ["back_in_stock"]


@pytest.mark.asyncio
async def test_fetch_stock_page_falls_back_to_chromium_for_js_spa(monkeypatch):
    import httpx
    from argos.providers.stock_page import fetch_stock_page

    class _FakeResp:
        def __init__(self, status_code: int, text: str):
            self.status_code = status_code
            self.text = text

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url: str):
            # Static HTTP shell lacks stock/price JSON-LD (client-rendered SPA)
            return _FakeResp(200, "<html><head><title>SPA Store</title></head><body><div id='root'></div></body></html>")

    async def fake_chromium(url: str):
        return (
            200,
            """
            <html><body><main>
              <h1>Hydrated SPA Product</h1>
              <script type="application/ld+json">
                {"@type":"Product","name":"Hydrated SPA Product","offers":{"@type":"Offer","price":"149.00","availability":"https://schema.org/InStock"}}
              </script>
            </main></body></html>
            """,
        )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr("argos.providers.stock_page.is_browser_available", lambda: True)
    monkeypatch.setattr("argos.providers.stock_page._fetch_stock_page_chromium", fake_chromium)

    status, err = await fetch_stock_page("https://spa-store.example.com/p/1", Settings(database_url="sqlite:///:memory:"))
    assert err is None
    assert status is not None
    assert status.in_stock is True
    assert status.price_usd == 149.0
    assert status.title == "Hydrated SPA Product"


def test_target_disabled_placeholder_without_price_is_indeterminate():
    html = """
    <html><body><main>
      <h1>LEGO Art LOVE Collectible Building Set 31214</h1>
      <button type="button" disabled="">Add to cart</button>
    </main></body></html>
    """
    st = parse_stock_page(html, "https://www.target.com/p/lego-art-love/-/A-92538309")
    assert st.in_stock is None
    assert "Target" in st.reason or "withheld" in st.reason
