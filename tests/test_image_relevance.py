"""Tests for relevance-filtered product image selection and SearXNG image discovery."""

import httpx
import pytest

from argos.image_fetcher import fetch_product_image, is_valid_candidate_url, score_image_candidate


def test_blocked_spam_domains_and_relevance_scoring():
    assert not is_valid_candidate_url("https://egypt-museum.com/wp-content/uploads/tomb.jpg")
    assert not is_valid_candidate_url("https://thumbs.dreamstime.com/b/christmas-294687751.jpg")
    assert not is_valid_candidate_url("https://suncatcherstudio.com/basketball.jpg")

    # Zero token overlap (like Tomb of Tutankhamun or basketball court) scores 0 and is rejected
    assert (
        score_image_candidate(
            "MalWood Cherry Hydraulic Throwout Bearing",
            "https://example.com/basketball.jpg",
            title="Basketball Court Diagram",
            page_url="https://example.com/basketball",
        )
        == 0
    )

    # Matching brand + model + product tokens scores strongly positive
    sc = score_image_candidate(
        "Werther P50/24AL Silent Compressor",
        "https://www.obsessedgarage.com/cdn/shop/products/HQ4A9985.jpg",
        title="Werther P50/24AL Silent Piston Air Compressor",
        page_url="https://www.obsessedgarage.com/products/werther-p50-24al",
    )
    assert sc >= 6


@pytest.mark.asyncio
async def test_fetch_product_image_rejects_irrelevant_searxng_top_slot(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "searxng":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "Amphitheatre Architecture",
                            "url": "https://example.org/amphitheatre",
                            "img_src": "https://example.org/amphitheatre.jpg",
                        },
                        {
                            "title": "McLeod RST Twin Disc Clutch Kit 6913-07",
                            "url": "https://www.summitracing.com/parts/mcl-6913-07",
                            "img_src": "https://static.summitracing.com/mcl-6913-07.jpg",
                        },
                    ]
                },
            )
        if request.url.host == "static.summitracing.com":
            return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"J" * 4096)
        return httpx.Response(404)

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "argos.image_fetcher.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(handler)}),
    )

    res = await fetch_product_image(
        item_name="McLeod RST Twin Disc Clutch Kit 6913-07",
        search_queries=["McLeod 6913-07"],
        searxng_url="http://searxng:8080",
    )
    assert res["image_url"] == "https://static.summitracing.com/mcl-6913-07.jpg"
    assert res["image_data"] is not None
