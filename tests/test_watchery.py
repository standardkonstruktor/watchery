from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import send_notifications as send_notifications_module  # noqa: E402
import stock_proxy as stock_proxy_module  # noqa: E402
import sync_watches as sync_watches_module  # noqa: E402
import wait_for_checks as wait_for_checks_module  # noqa: E402
from needs_browser import needs_browser  # noqa: E402
from prepare_datastore import prepare_datastore  # noqa: E402
from sanitize_datastore import sanitize_and_mark, scrub_value  # noqa: E402
from stock_proxy import (  # noqa: E402
    ProductMetadata,
    StockProxyError,
    parse_search_feed,
    parse_search_products,
    render_product_html,
)
from wait_for_checks import wait_for_checks  # noqa: E402
from watchery_common import (  # noqa: E402
    ConfigError,
    NotificationConfigError,
    WatcheryError,
    build_watch_payload,
    load_watch_config,
    notification_urls_from_env,
)


@pytest.fixture(autouse=True)
def clear_stock_proxy_cache() -> None:
    """Keep the adapter's response cache from leaking between tests."""
    stock_proxy_module._cache_clear()


def test_repository_configuration_is_valid() -> None:
    config = load_watch_config(ROOT / "config" / "watches.yml")
    watches = {watch["id"]: watch for watch in config["watches"]}
    assert len(watches) == 12
    assert {watch["mode"] for watch in watches.values()} == {"text", "restock"}
    assert watches["bosquefeliz-grimms-brand"]["filter_text_removed"] is False
    assert watches["espaciodemita-grimms-category"]["filter_text_removed"] is False
    assert watches["waldorfshop-grimms-nature-semicircles"]["mode"] == "restock"
    assert watches["mumuchu-grimms-rainbow-semicircles"]["mode"] == "restock"


def test_adapter_watch_urls_match_adapter_routes() -> None:
    config = load_watch_config(ROOT / "config" / "watches.yml")
    adapter_urls = [
        watch["url"]
        for watch in config["watches"]
        if "host.docker.internal" in watch["url"]
    ]
    patterns = (
        r"http://host\.docker\.internal:5055/product/[a-z0-9-]+",
        r"http://host\.docker\.internal:5055/shopify/"
        r"[a-z0-9.-]+/product/[a-z0-9-]+",
        r"http://host\.docker\.internal:5055/woo/"
        r"[a-z0-9.-]+/page/[a-z0-9/_-]+",
        r"http://host\.docker\.internal:5056/search/"
        r"[a-z0-9 ._&'()#-]+(?:\?contains=[a-z0-9-]+)?",
    )

    assert len(adapter_urls) == 9
    for url in adapter_urls:
        assert any(re.fullmatch(pattern, url) for pattern in patterns), (
            f"Unknown adapter route: {url}"
        )


LISTING_WATCH_URL = "http://host.docker.internal:5055/woo/example.com/page/grimms"


def listing_config() -> dict[str, object]:
    return {
        "version": 1,
        "defaults": {},
        "watches": [
            {
                "id": "example-listing",
                "title": "Example listing",
                "url": LISTING_WATCH_URL,
                "mode": "text",
                "filter_text_removed": False,
            }
        ],
    }


class FakeChangedetection:
    """Minimal API double for the watch synchronization tests."""

    def __init__(self) -> None:
        self.watches = {
            "watch-1": {
                "url": LISTING_WATCH_URL,
                "title": "Example listing",
                "check_count": 7,
                "last_changed": 0,
            }
        }
        self.deleted: list[str] = []
        self.next_uuid = 2

    def get(self, path: str, **_kwargs: object) -> dict[str, object]:
        if path == "watch":
            return {uuid: dict(watch) for uuid, watch in self.watches.items()}
        return dict(self.watches[path.split("/", 1)[1]])

    def post(self, _path: str, json_body=None, **_kwargs: object) -> dict[str, str]:
        uuid = f"watch-{self.next_uuid}"
        self.next_uuid += 1
        self.watches[uuid] = {
            "url": (json_body or {}).get("url", ""),
            "title": (json_body or {}).get("title", ""),
            "check_count": 0,
            "last_changed": 0,
        }
        return {"uuid": uuid}

    def put(self, path: str, json_body=None, **_kwargs: object) -> None:
        self.watches[path.split("/", 1)[1]].update(json_body or {})

    def delete(self, path: str, **_kwargs: object) -> None:
        uuid = path.split("/", 1)[1]
        self.deleted.append(uuid)
        del self.watches[uuid]


def test_sync_watches_keeps_existing_baselines_by_default() -> None:
    api = FakeChangedetection()

    state = sync_watches_module.sync_watches(api, listing_config(), [], [])

    assert api.deleted == []
    assert state["created"] == 0
    assert state["updated"] == 1
    assert state["watches"]["watch-1"]["check_count_before"] == 7


def test_sync_watches_can_reset_a_baseline() -> None:
    api = FakeChangedetection()

    state = sync_watches_module.sync_watches(
        api,
        listing_config(),
        [],
        [],
        reset_ids={"example-listing"},
    )

    assert api.deleted == ["watch-1"]
    assert state["deleted"] == 1
    assert state["created"] == 1
    (new_uuid,) = state["watches"]
    assert new_uuid != "watch-1"
    assert state["watches"][new_uuid]["check_count_before"] == 0


SAMPLE_SHOPKIT_FEED = """# Search results for: "example-product"

Products found at Example Store (https://example.com/): 1

## [Example Product](https://example.com/product/example-product)

- Price: 44,70 €
- Availability: out of stock

Example description.
"""


def test_shopkit_feed_is_converted_to_restock_metadata() -> None:
    metadata = parse_search_feed(SAMPLE_SHOPKIT_FEED)

    assert metadata.name == "Example Product"
    assert metadata.price == 44.7
    assert metadata.currency == "EUR"
    assert metadata.availability == "out_of_stock"

    document = render_product_html(metadata)
    assert '"availability": "https://schema.org/OutOfStock"' in document
    assert '"price": 44.7' in document


def test_shopkit_feed_detects_in_stock() -> None:
    feed = SAMPLE_SHOPKIT_FEED.replace("out of stock", "in stock")

    metadata = parse_search_feed(feed)

    assert metadata.in_stock is True
    assert "https://schema.org/InStock" in render_product_html(metadata)


def test_shopkit_feed_rejects_unknown_availability() -> None:
    feed = SAMPLE_SHOPKIT_FEED.replace("out of stock", "ask us")

    with pytest.raises(StockProxyError, match="Unrecognised availability"):
        parse_search_feed(feed)


def test_shopkit_search_yields_every_complete_product() -> None:
    second = (
        "## [Rainbow Board](https://example.com/product/rainbow-board)\n\n"
        "- Price: 56,35 €\n"
        "- Availability: in stock\n"
    )
    feed = SAMPLE_SHOPKIT_FEED + "\n" + second

    products = parse_search_products(feed)

    assert [product.name for product in products] == [
        "Example Product",
        "Rainbow Board",
    ]
    assert products[0].in_stock is False
    assert products[1].in_stock is True
    assert products[1].price == 56.35


def test_shopkit_search_skips_an_incomplete_product() -> None:
    incomplete = (
        "## [No Price](https://example.com/product/no-price)\n\n"
        "- Availability: in stock\n"
    )

    products = parse_search_products(SAMPLE_SHOPKIT_FEED + "\n" + incomplete)

    assert [product.name for product in products] == ["Example Product"]


@pytest.mark.parametrize(
    "availability",
    ["unavailable", "not available", "not in stock", "out of stock"],
)
def test_shopkit_negative_availability_never_means_in_stock(
    availability: str,
) -> None:
    feed = SAMPLE_SHOPKIT_FEED.replace("out of stock", availability)

    metadata = parse_search_feed(feed)

    assert metadata.in_stock is False
    assert metadata.availability == "out_of_stock"


def test_shopkit_feed_rejects_a_different_product() -> None:
    feed = SAMPLE_SHOPKIT_FEED.replace(
        "https://example.com/product/example-product",
        "https://example.com/product/another-product",
    )

    with pytest.raises(StockProxyError, match="different product"):
        parse_search_feed(feed, expected_handle="example-product")


def test_product_json_ld_cannot_close_the_script_element() -> None:
    metadata = ProductMetadata(
        name="</script><script>alert('x')</script>",
        url="https://example.com/product/example-product",
        price=1.0,
        currency="EUR",
        availability="in_stock",
    )

    document = render_product_html(metadata)

    assert "</script><script>" not in document
    assert "\\u003c/script\\u003e" in document


def test_shopkit_http_client_errors_are_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def fake_urlopen(request: object, timeout: int) -> object:
        nonlocal calls
        calls += 1
        raise stock_proxy_module.HTTPError(
            request.full_url,
            401,
            "Unauthorized",
            None,
            None,
        )

    monkeypatch.setattr(stock_proxy_module, "urlopen", fake_urlopen)

    with pytest.raises(StockProxyError, match="401"):
        stock_proxy_module._fetch_text(
            stock_proxy_module.Request("https://r.jina.ai/https://example.com"),
            timeout=1,
            attempts=2,
        )

    assert calls == 1


def test_shopkit_feed_falls_back_to_cors_dev(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        status = 200

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            return SAMPLE_SHOPKIT_FEED.encode("utf-8")

    requests: list[object] = []

    def fake_urlopen(request: object, timeout: int) -> FakeResponse:
        requests.append(request)
        if request.full_url.startswith("https://proxy.cors.dev/"):
            return FakeResponse()
        raise OSError("Direct Shopkit route blocked")

    monkeypatch.setattr(stock_proxy_module, "urlopen", fake_urlopen)
    monkeypatch.setattr(stock_proxy_module.time, "sleep", lambda _seconds: None)

    feed = stock_proxy_module.fetch_search_feed(
        "https://ursinho-a-galope.shopk.it",
        "example-product",
    )

    assert feed == SAMPLE_SHOPKIT_FEED
    assert len(requests) == 3
    assert requests[-1].full_url.startswith("https://proxy.cors.dev/https://")
    assert "_watchery=" in requests[-1].full_url


def test_shopkit_feed_rejects_an_invalid_direct_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        status = 200

        def __init__(self, body: str) -> None:
            self.body = body

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            return self.body.encode("utf-8")

    requests: list[object] = []

    def fake_urlopen(request: object, timeout: int) -> FakeResponse:
        requests.append(request)
        if request.full_url.startswith("https://proxy.cors.dev/"):
            return FakeResponse(SAMPLE_SHOPKIT_FEED)
        return FakeResponse("<html>bot challenge</html>")

    monkeypatch.setattr(stock_proxy_module, "urlopen", fake_urlopen)
    monkeypatch.setattr(stock_proxy_module.time, "sleep", lambda _seconds: None)

    feed = stock_proxy_module.fetch_search_feed(
        "https://ursinho-a-galope.shopk.it",
        "example-product",
    )

    assert feed == SAMPLE_SHOPKIT_FEED
    assert len(requests) == 2
    assert requests[-1].full_url.startswith("https://proxy.cors.dev/")


def test_shopkit_feed_falls_back_to_fresh_firecrawl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        status = 200

        def __init__(self, body: str) -> None:
            self.body = body

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            return self.body.encode("utf-8")

    requests: list[object] = []

    def fake_urlopen(request: object, timeout: int) -> FakeResponse:
        requests.append(request)
        if request.full_url == "https://api.firecrawl.dev/v2/scrape":
            return FakeResponse(
                json.dumps(
                    {
                        "success": True,
                        "data": {
                            "markdown": SAMPLE_SHOPKIT_FEED,
                            "metadata": {"statusCode": 200},
                        },
                    }
                )
            )
        raise OSError("Earlier route blocked")

    monkeypatch.setattr(stock_proxy_module, "urlopen", fake_urlopen)
    monkeypatch.setattr(stock_proxy_module.time, "sleep", lambda _seconds: None)

    feed = stock_proxy_module.fetch_search_feed(
        "https://ursinho-a-galope.shopk.it",
        "example-product",
    )

    assert feed == SAMPLE_SHOPKIT_FEED
    assert len(requests) == 7
    firecrawl_request = requests[-1]
    assert firecrawl_request.get_method() == "POST"
    payload = json.loads(firecrawl_request.data.decode("utf-8"))
    assert payload["maxAge"] == 0
    assert payload["storeInCache"] is False
    assert payload["formats"] == ["markdown"]
    assert "_watchery=" in payload["url"]
    assert "Authorization" not in firecrawl_request.headers


def test_shopkit_feed_falls_back_to_jina_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        status = 200

        def __init__(self, body: str) -> None:
            self.body = body

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            return self.body.encode("utf-8")

    requests: list[object] = []

    def fake_urlopen(request: object, timeout: int) -> FakeResponse:
        requests.append(request)
        if request.full_url == "https://api.firecrawl.dev/v2/scrape":
            return FakeResponse('{"success":false,"error":"rate limited"}')
        if request.full_url.startswith("https://r.jina.ai/"):
            return FakeResponse(SAMPLE_SHOPKIT_FEED)
        raise OSError("Earlier route blocked")

    monkeypatch.setattr(stock_proxy_module, "urlopen", fake_urlopen)
    monkeypatch.setattr(stock_proxy_module.time, "sleep", lambda _seconds: None)

    feed = stock_proxy_module.fetch_search_feed(
        "https://ursinho-a-galope.shopk.it",
        "example-product",
    )

    assert feed == SAMPLE_SHOPKIT_FEED
    assert len(requests) == 5
    assert requests[-1].full_url.startswith("https://r.jina.ai/https://")
    assert requests[-1].get_header("X-no-cache") == "true"
    assert "_watchery=" in requests[-1].full_url


SAMPLE_SHOPIFY_PRODUCT_HTML = (
    '<html><head><script type="application/ld+json">'
    '{"@context": "https://schema.org", "@type": "Product", '
    '"name": "Natural Semi-circles", '
    '"url": "https://example.com/products/natural-semicircles", '
    '"offers": {"@type": "Offer", '
    '"availability": "https://schema.org/OutOfStock", '
    '"price": "54.90", "priceCurrency": "EUR"}}'
    "</script></head><body></body></html>"
)


def test_shopify_product_html_is_converted_to_restock_metadata() -> None:
    metadata = stock_proxy_module.parse_shopify_product_html(
        SAMPLE_SHOPIFY_PRODUCT_HTML,
        expected_handle="natural-semicircles",
    )

    assert metadata.name == "Natural Semi-circles"
    assert metadata.price == 54.9
    assert metadata.currency == "EUR"
    assert metadata.availability == "out_of_stock"
    assert "https://schema.org/OutOfStock" in render_product_html(metadata)


def test_shopify_product_is_in_stock_when_any_variant_is_available() -> None:
    document = SAMPLE_SHOPIFY_PRODUCT_HTML.replace(
        '"offers": {"@type": "Offer", "availability": "https://schema.org/OutOfStock", '
        '"price": "54.90", "priceCurrency": "EUR"}',
        '"offers": ['
        '{"@type": "Offer", "availability": "https://schema.org/OutOfStock", '
        '"price": "54.90", "priceCurrency": "EUR"}, '
        '{"@type": "Offer", "availability": "https://schema.org/InStock", '
        '"price": "59.90", "priceCurrency": "EUR"}]',
    )

    metadata = stock_proxy_module.parse_shopify_product_html(document)

    assert metadata.availability == "in_stock"
    assert metadata.price == 54.9
    assert "https://schema.org/InStock" in render_product_html(metadata)


def test_shopify_product_ignores_other_products_on_the_page() -> None:
    unrelated = (
        '<script type="application/ld+json">'
        '{"@type": "Product", "name": "Recommended Product", '
        '"url": "https://example.com/products/recommended-product", '
        '"offers": {"@type": "Offer", '
        '"availability": "https://schema.org/InStock", '
        '"price": "9.90", "priceCurrency": "EUR"}}'
        "</script>"
    )

    metadata = stock_proxy_module.parse_shopify_product_html(
        unrelated + SAMPLE_SHOPIFY_PRODUCT_HTML,
        expected_handle="natural-semicircles",
    )

    assert metadata.name == "Natural Semi-circles"
    assert metadata.availability == "out_of_stock"


def test_shopify_product_ignores_unparseable_json_ld() -> None:
    document = (
        '<script type="application/ld+json">not json</script>'
        + SAMPLE_SHOPIFY_PRODUCT_HTML
    )

    metadata = stock_proxy_module.parse_shopify_product_html(document)

    assert metadata.name == "Natural Semi-circles"


def test_shopify_product_without_metadata_is_rejected() -> None:
    with pytest.raises(StockProxyError, match="did not contain Product metadata"):
        stock_proxy_module.parse_shopify_product_html("<html></html>")


def test_product_list_hides_out_of_stock_products() -> None:
    products = [
        ProductMetadata(
            name="Available Board",
            url="https://example.com/available",
            price=42.4,
            currency="EUR",
            availability="in_stock",
        ),
        ProductMetadata(
            name="Gone Board",
            url="https://example.com/gone",
            price=10.0,
            currency="EUR",
            availability="out_of_stock",
        ),
    ]

    document = stock_proxy_module.render_product_list_html("Example Store", products)

    assert "Available Board" in document
    assert "Gone Board" not in document
    assert 'name="watchery-kind" content="product-list"' in document
    assert "No products in stock." in stock_proxy_module.render_product_list_html(
        "Example Store", [products[1]]
    )


def test_product_list_does_not_track_price_changes() -> None:
    def board(price: float) -> ProductMetadata:
        return ProductMetadata(
            name="Rainbow Board",
            url="https://example.com/rainbow-board",
            price=price,
            currency="EUR",
            availability="in_stock",
        )

    document = stock_proxy_module.render_product_list_html(
        "Example Store", [board(42.4)]
    )

    assert "Rainbow Board" in document
    assert "42.40" not in document
    assert document == stock_proxy_module.render_product_list_html(
        "Example Store", [board(39.9)]
    )


SAMPLE_WOO_CATEGORY_HTML = """
<ul class="products columns-4">
<li class="product type-product post-1 status-publish instock product_cat-grimms">
  <a href="https://example.com/producto/rainbow/"
     class="woocommerce-LoopProduct-link woocommerce-loop-product__link">
    <h2 class="woocommerce-loop-product__title">Plataforma de p&eacute;talos</h2>
    <span class="price"><span class="woocommerce-Price-amount amount">
      <bdi>56,35&nbsp;<span class="woocommerce-Price-currencySymbol">&euro;</span></bdi>
    </span></span>
  </a>
</li>
<li class="product type-product post-2 status-publish outofstock product_cat-grimms">
  <a href="https://example.com/producto/sold-out/"
     class="woocommerce-LoopProduct-link woocommerce-loop-product__link">
    <h2 class="woocommerce-loop-product__title">Agotado</h2>
    <span class="price"><del><span class="woocommerce-Price-amount amount">
      <bdi>74,95&nbsp;<span class="woocommerce-Price-currencySymbol">&euro;</span></bdi>
    </span></del> <ins><span class="woocommerce-Price-amount amount">
      <bdi>56,35&nbsp;<span class="woocommerce-Price-currencySymbol">&euro;</span></bdi>
    </span></ins></span>
  </a>
</li>
</ul>
"""


def test_woo_category_products_are_read_from_the_grid() -> None:
    products = stock_proxy_module.parse_woo_category_html(SAMPLE_WOO_CATEGORY_HTML)

    assert len(products) == 2
    assert products[0].name == "Plataforma de pétalos"
    assert products[0].availability == "in_stock"
    assert products[0].price == 56.35
    assert products[0].url == "https://example.com/producto/rainbow/"
    assert products[1].availability == "out_of_stock"
    assert products[1].price == 56.35

    document = stock_proxy_module.render_product_list_html("Mita", products)
    assert "Plataforma de pétalos" in document
    assert "Agotado" not in document


def test_woo_category_path_cannot_escape_the_store() -> None:
    with pytest.raises(StockProxyError, match="Invalid category path"):
        stock_proxy_module.fetch_woo_category_page("example.com", "../admin")


def test_shopify_host_and_handle_are_validated() -> None:
    with pytest.raises(StockProxyError, match="Invalid Shopify host"):
        stock_proxy_module.fetch_shopify_product("localhost:5000", "product")
    with pytest.raises(StockProxyError, match="Invalid product handle"):
        stock_proxy_module.fetch_shopify_product("example.com", "../product")


def test_fetch_stops_when_the_time_budget_is_gone() -> None:
    request = stock_proxy_module.Request("https://example.com")

    with pytest.raises(StockProxyError, match="time budget was exhausted"):
        stock_proxy_module._fetch_text(
            request,
            timeout=30,
            attempts=1,
            deadline=stock_proxy_module.time.monotonic() - 1,
        )


def test_fetch_never_waits_longer_than_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeouts: list[float] = []

    class FakeResponse:
        status = 200

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            return b"ok"

    def fake_urlopen(request: object, timeout: float) -> FakeResponse:
        timeouts.append(timeout)
        return FakeResponse()

    monkeypatch.setattr(stock_proxy_module, "urlopen", fake_urlopen)

    stock_proxy_module._fetch_text(
        stock_proxy_module.Request("https://example.com"),
        timeout=30,
        attempts=1,
        deadline=stock_proxy_module.time.monotonic() + 2,
    )

    assert timeouts
    assert all(0 < value <= 2 for value in timeouts)


def test_repeated_requests_are_served_from_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    class FakeResponse:
        status = 200

        def __init__(self, body: str) -> None:
            self.body = body

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            return self.body.encode("utf-8")

    def fake_urlopen(request: object, timeout: float) -> FakeResponse:
        calls.append(request)
        return FakeResponse(SAMPLE_SHOPKIT_FEED)

    monkeypatch.setattr(stock_proxy_module, "urlopen", fake_urlopen)

    first = stock_proxy_module.fetch_search_feed(
        "https://ursinho-a-galope.shopk.it",
        "example-product",
    )
    second = stock_proxy_module.fetch_search_feed(
        "https://ursinho-a-galope.shopk.it",
        "example-product",
    )

    assert first == second == SAMPLE_SHOPKIT_FEED
    assert len(calls) == 1


def test_the_cache_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    class FakeResponse:
        status = 200

        def __init__(self, body: str) -> None:
            self.body = body

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            return self.body.encode("utf-8")

    def fake_urlopen(request: object, timeout: float) -> FakeResponse:
        calls.append(request)
        return FakeResponse(SAMPLE_SHOPKIT_FEED)

    monkeypatch.setattr(stock_proxy_module, "urlopen", fake_urlopen)
    monkeypatch.setattr(stock_proxy_module, "CACHE_TTL_SECONDS", 0.0)

    for _ in range(2):
        stock_proxy_module.fetch_search_feed(
            "https://ursinho-a-galope.shopk.it",
            "example-product",
        )

    assert len(calls) == 2


def test_the_adapter_answers_with_a_timeout_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.request
    from http.server import ThreadingHTTPServer
    import threading

    def timeout_fetch(*_args: object, **_kwargs: object) -> list[object]:
        raise stock_proxy_module.StockProxyTimeout(
            "The adapter time budget was exhausted before the answer was ready"
        )

    monkeypatch.setattr(stock_proxy_module, "fetch_woo_category_page", timeout_fetch)

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        stock_proxy_module.build_handler("https://example.com"),
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{port}/woo/example.com/page/grimms"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(url, timeout=10)
    finally:
        server.shutdown()
        server.server_close()

    assert excinfo.value.code == 504
    assert "time budget was exhausted" in excinfo.value.read().decode("utf-8")


def test_text_watch_payload_uses_content_filter() -> None:
    config = load_watch_config(ROOT / "config" / "watches.yml")
    watch = next(
        item for item in config["watches"] if item["id"] == "nailland-coming-soon"
    )
    payload = build_watch_payload(watch, config["defaults"], ["discord://id/token"])

    assert payload["processor"] == "text_json_diff"
    assert payload["fetch_backend"] == "html_webdriver"
    assert payload["include_filters"] == [
        "#page-title, article.node-page .field-name-body .field-item"
    ]
    assert payload["notification_urls"] == ["discord://id/token"]
    assert payload["paused"] is False


def test_restock_watch_payload_uses_stock_only_mode() -> None:
    config = load_watch_config(ROOT / "config" / "watches.yml")
    watch = next(
        item
        for item in config["watches"]
        if item["id"] == "galope-grimms-rectangular-bases"
    )
    payload = build_watch_payload(watch, config["defaults"], ["ntfys://topic"])

    assert payload["processor"] == "restock_diff"
    assert payload["fetch_backend"] == "html_requests"
    assert payload["url"] == (
        "http://host.docker.internal:5055/product/bases-retagulares-natural-grimm-s"
    )
    assert payload["link_to_open"] == (
        "https://loja.ursinhoagalope.pt/product/bases-retagulares-natural-grimm-s"
    )
    assert payload["processor_config_restock_diff"] == {
        "in_stock_processing": "in_stock_only",
        "follow_price_changes": False,
    }
    assert "Open: {{watch_open_url}}" in payload["notification_body"]


def test_notification_urls_are_built_from_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "DISCORD_WEBHOOK_URL",
        "https://discord.com/api/webhooks/123456789/secret-token_ABC?thread_id=42",
    )
    monkeypatch.setenv("NTFY_TOPIC", "watchery-private_topic")

    urls, sensitive_values = notification_urls_from_env()

    assert urls[0] == "discord://123456789/secret-token_ABC?thread=42"
    assert urls[1].startswith("ntfys://watchery-private_topic?priority=high")
    assert "watchery-private_topic" in sensitive_values
    assert "secret-token_ABC" in sensitive_values


def test_invalid_ntfy_topic_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/123/token"
    )
    monkeypatch.setenv("NTFY_TOPIC", "not a valid topic")

    with pytest.raises(NotificationConfigError):
        notification_urls_from_env()


class _DeliveryResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload
        self.ok = True
        self.status_code = 200
        self.text = json.dumps(payload)

    def json(self) -> dict[str, object]:
        return self._payload


def test_notification_test_reports_where_messages_went(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(
        "DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/123/token"
    )
    monkeypatch.setenv("NTFY_TOPIC", "watchery-topic")
    calls: list[tuple[str, dict[str, object]]] = []

    def fake_post(url: str, **kwargs: object) -> _DeliveryResponse:
        calls.append((url, kwargs))
        if url.startswith("https://discord.com/"):
            return _DeliveryResponse(
                {"id": "message-1", "channel_id": "channel-1", "guild_id": "guild-1"}
            )
        return _DeliveryResponse({"id": "ntfy-1"})

    monkeypatch.setattr(send_notifications_module.requests, "post", fake_post)

    send_notifications_module.send_both("Watchery test", "Hello")

    assert calls[0][1]["params"] == {"wait": "true"}
    output = capsys.readouterr().out
    assert "https://discord.com/channels/guild-1/channel-1/message-1" in output
    fingerprint = send_notifications_module.topic_fingerprint("watchery-topic")
    assert f"topic_fingerprint={fingerprint}" in output
    assert "watchery-topic" not in output


def test_notification_test_fails_without_delivery_identifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/123/token"
    )
    monkeypatch.setenv("NTFY_TOPIC", "watchery-topic")
    monkeypatch.setattr(
        send_notifications_module.requests,
        "post",
        lambda url, **kwargs: _DeliveryResponse({}),
    )

    with pytest.raises(WatcheryError, match="returned no"):
        send_notifications_module.send_both("Watchery test", "Hello")


def test_notification_test_resolves_the_webhook_destination(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(
        "DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/123/token"
    )
    monkeypatch.setenv("NTFY_TOPIC", "watchery-topic")
    monkeypatch.setattr(
        send_notifications_module.requests,
        "post",
        lambda url, **kwargs: _DeliveryResponse({"id": "message-1"}),
    )
    monkeypatch.setattr(
        send_notifications_module.requests,
        "get",
        lambda url, **kwargs: _DeliveryResponse(
            {"name": "Watchery", "channel_id": "channel-2", "guild_id": "guild-2"}
        ),
    )

    send_notifications_module.send_both("Watchery test", "Hello", describe=True)

    output = capsys.readouterr().out
    assert "Discord webhook name='Watchery'" in output
    assert "https://discord.com/channels/guild-2/channel-2/message-1" in output


def test_scrubber_removes_runtime_secrets() -> None:
    source = {
        "notification_urls": ["discord://id/token"],
        "nested": {"api_access_token": "token", "safe": "value"},
        "list": [{"notification_errors_urls": ["ntfys://topic"]}],
    }

    result = scrub_value(source)

    assert result["notification_urls"] == []
    assert result["nested"]["api_access_token"] == ""
    assert result["nested"]["safe"] == "value"
    assert result["list"][0]["notification_errors_urls"] == []


def test_duplicate_urls_are_rejected(tmp_path: Path) -> None:
    config_file = tmp_path / "watches.yml"
    config_file.write_text(
        """version: 1
watches:
  - id: one
    url: https://example.com
  - id: two
    url: https://example.com
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="Duplicate watch URL"):
        load_watch_config(config_file)


def test_current_watches_need_browser_for_anti_bot_sites() -> None:
    assert needs_browser(ROOT / "config" / "watches.yml") is True


def test_default_browser_backend_starts_browser_service(tmp_path: Path) -> None:
    config_file = tmp_path / "watches.yml"
    config_file.write_text(
        """version: 1
defaults:
  fetch_backend: html_webdriver
watches:
  - id: browser-watch
    url: https://example.com
""",
        encoding="utf-8",
    )

    assert needs_browser(config_file) is True


def test_prepare_datastore_pauses_restored_watches(tmp_path: Path) -> None:
    import json

    datastore = tmp_path / "datastore"
    watch_dir = datastore / "watch-id"
    watch_dir.mkdir(parents=True)
    (watch_dir / "watch.json").write_text(
        json.dumps({"paused": False, "notification_urls": ["discord://id/token"]}),
        encoding="utf-8",
    )
    (datastore / "changedetection.json").write_text(
        json.dumps(
            {
                "settings": {
                    "application": {
                        "all_paused": True,
                        "all_muted": True,
                        "notification_urls": ["discord://id/token"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    queue_dir = datastore / "notifications"
    queue_dir.mkdir()
    (queue_dir / "pending.json").write_text("credential", encoding="utf-8")

    paused_count, settings_updated = prepare_datastore(datastore)

    assert paused_count == 1
    assert settings_updated is True
    watch = json.loads((watch_dir / "watch.json").read_text(encoding="utf-8"))
    assert watch["paused"] is True
    assert watch["notification_urls"] == []
    assert not queue_dir.exists()
    settings = json.loads(
        (datastore / "changedetection.json").read_text(encoding="utf-8")
    )
    application = settings["settings"]["application"]
    assert application["all_paused"] is False
    assert application["all_muted"] is False
    assert application["notification_urls"] == []


def test_prepare_datastore_raises_the_request_timeout(tmp_path: Path) -> None:
    datastore = tmp_path / "datastore"
    datastore.mkdir(parents=True)
    (datastore / "changedetection.json").write_text(
        json.dumps(
            {
                "settings": {
                    "application": {"all_muted": False},
                    "requests": {"timeout": 45, "workers": 5},
                }
            }
        ),
        encoding="utf-8",
    )

    prepare_datastore(datastore)

    settings = json.loads(
        (datastore / "changedetection.json").read_text(encoding="utf-8")
    )
    requests_settings = settings["settings"]["requests"]
    assert requests_settings["timeout"] == 90
    assert requests_settings["workers"] == 5
    assert settings["settings"]["application"]["all_muted"] is False


def test_error_notification_names_the_run_and_last_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_path = tmp_path / "run-report.json"
    report_path.write_text(
        json.dumps(
            {
                "watches": [
                    {
                        "id": "espaciodemita-grimms-category",
                        "title": "El Espacio de Mita - Grimm's category",
                        "url": "http://host.docker.internal:5055/woo/example",
                        "error": "fetch: read timed out (read timeout=45)",
                        "last_successful_check": 1797432695,
                        "check_count": 8,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    sent: dict[str, object] = {}

    def fake_send_both(
        title: str, message: str, url: str | None = None, **_kwargs
    ) -> None:
        sent["title"] = title
        sent["message"] = message
        sent["url"] = url

    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "standardkonstruktor/watchery")
    monkeypatch.setenv("GITHUB_RUN_ID", "49824436608")
    monkeypatch.setattr(send_notifications_module, "send_both", fake_send_both)

    assert send_notifications_module.report_errors(report_path) is True

    message = str(sent["message"])
    assert (
        "https://github.com/standardkonstruktor/watchery/actions/runs/49824436608"
        in message
    )
    assert "El Espacio de Mita - Grimm's category" in message
    assert "http://host.docker.internal:5055/woo/example" in message
    assert "Last successful check:" in message
    assert "Checks so far: 8" in message
    assert sent["url"] == (
        "https://github.com/standardkonstruktor/watchery/actions/runs/49824436608"
    )


def test_wait_report_includes_notification_delivery_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeApi:
        def get(self, path: str, **_kwargs: object) -> dict[str, object]:
            if path == "watch":
                return {"status": "OK"}
            if path == "systeminfo":
                return {"checking_now": [], "queue_size": 0}
            if path == "watch/watch-id":
                return {
                    "check_count": 1,
                    "last_changed": 123,
                    "last_error": False,
                    "last_notification_error": "Discord delivery failed",
                }
            raise AssertionError(f"Unexpected API path: {path}")

    sleeps: list[float] = []
    monkeypatch.setattr(
        wait_for_checks_module.time, "sleep", lambda seconds: sleeps.append(seconds)
    )
    state = {
        "watches": {
            "watch-id": {
                "check_count_before": 0,
                "last_changed_before": 0,
                "title": "Example watch",
                "url": "https://example.com",
                "mode": "text",
            }
        }
    }

    report = wait_for_checks(FakeApi(), state, timeout_seconds=30, settle_seconds=5)

    assert sleeps == [5]
    assert report["changed_count"] == 1
    assert report["error_count"] == 1
    assert report["watches"][0]["notification_error"] == "Discord delivery failed"
    assert "notification: Discord delivery failed" in report["watches"][0]["error"]


def test_sanitizer_marker_is_not_created_when_a_secret_remains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "DISCORD_WEBHOOK_URL",
        "https://discord.com/api/webhooks/123456789/secret-token_ABC",
    )
    monkeypatch.setenv("NTFY_TOPIC", "watchery-private_topic")
    datastore = tmp_path / "datastore"
    datastore.mkdir()
    (datastore / "residual.bin").write_bytes(b"discord secret-token_ABC")
    marker = tmp_path / "datastore-sanitized"

    with pytest.raises(RuntimeError, match="runtime credential"):
        sanitize_and_mark(datastore, marker)

    assert not marker.exists()


def test_monitor_workflow_only_persists_stopped_sanitized_state() -> None:
    workflow = (ROOT / ".github" / "workflows" / "monitor.yml").read_text(
        encoding="utf-8"
    )

    assert "container-stopped" in workflow
    assert "hashFiles('.watchery-state/container-stopped')" in workflow
    assert "always() && hashFiles('.watchery-state/run-complete.json')" in workflow
    assert "watchery-state-${{ github.run_id }}-${{ github.run_attempt }}" in workflow
    assert 'if [ "$value" = "true" ]; then' in workflow
    assert "compose.actions.yaml:compose.browser.yaml" in workflow
    assert "scripts/stock_proxy.py" in workflow
    assert "host.docker.internal:host-gateway" in (
        ROOT / "compose.actions.yaml"
    ).read_text(encoding="utf-8")
