#!/usr/bin/env python3
"""Adapt Shopkit's agent search feed into product metadata for restock checks."""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import Request, urlopen

DEFAULT_SHOP_ORIGIN = "https://ursinho-a-galope.shopk.it"
DEFAULT_CANONICAL_HOST = "loja.ursinhoagalope.pt"
CORS_DEV_ORIGIN = "https://proxy.cors.dev/"
FIRECRAWL_SCRAPE_URL = "https://api.firecrawl.dev/v2/scrape"
JINA_READER_ORIGIN = "https://r.jina.ai/"
MAX_UPSTREAM_BYTES = 2 * 1024 * 1024
# changedetection.io gives up on a watch after 45-90 seconds. The adapter must
# always answer well before that, otherwise the watch is recorded as failed
# instead of the upstream shop being retried through the next route.
REQUEST_BUDGET_SECONDS = 30.0
UPSTREAM_ATTEMPT_SECONDS = 12.0
# The workflow's probe and the changedetection.io check ask for the same page
# minutes apart. A short-lived cache of successful answers keeps both of them
# on one upstream fetch and makes the check answer instantly.
CACHE_TTL_SECONDS = 300.0
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
)
HANDLE_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
HOST_PATTERN = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
SEARCH_QUERY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9 ._&'()#-]{0,60}$")
JSON_LD_PATTERN = re.compile(
    r"<script[^>]*application/ld\+json[^>]*>(?P<data>.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
# changedetection.io treats these Schema.org availability values as in stock.
SCHEMA_IN_STOCK_MARKERS = (
    "instock",
    "instoreonly",
    "limitedavailability",
    "onlineonly",
    "presale",
)
PRODUCT_PATTERN = re.compile(
    r"^## \[(?P<name>[^\]]+)\]\((?P<url>https?://[^)]+)\)", re.MULTILINE
)
AVAILABILITY_PATTERN = re.compile(
    r"^- Availability:\s*(?P<availability>.+?)\s*$", re.MULTILINE
)
PRICE_PATTERN = re.compile(
    r"^- Price:\s*(?P<price>[0-9]+(?:[.,][0-9]+)*)\s*€", re.MULTILINE
)


class StockProxyError(RuntimeError):
    """Raised when the upstream feed cannot be converted into product metadata."""


class StockProxyTimeout(StockProxyError):
    """Raised when the request budget runs out before an answer is ready."""


@dataclass(frozen=True)
class ProductMetadata:
    name: str
    url: str
    price: float
    currency: str
    availability: str

    @property
    def in_stock(self) -> bool:
        return self.availability == "in_stock"


_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, str]] = {}


def _deadline(seconds: float | None = None) -> float:
    """Return the monotonic timestamp at which a request must be abandoned."""
    budget = REQUEST_BUDGET_SECONDS if seconds is None else seconds
    return time.monotonic() + budget


def _attempt_timeout(deadline: float | None, cap: float) -> float:
    """Return the timeout for the next attempt, bounded by the deadline."""
    if deadline is None:
        return cap
    remaining = deadline - time.monotonic()
    if remaining <= 0.5:
        raise StockProxyTimeout(
            "The adapter time budget was exhausted before the answer was ready"
        )
    return min(cap, remaining)


def _retry_delay(attempt: int, deadline: float | None) -> float:
    """Return a retry delay that still leaves room inside the deadline."""
    delay = float(attempt + 1)
    if deadline is not None and deadline - time.monotonic() <= delay:
        return 0.0
    return delay


def _cache_get(key: str) -> str | None:
    """Return a cached upstream body that is still fresh enough to use."""
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is None:
            return None
        expires_at, body = entry
        if expires_at <= time.monotonic():
            _CACHE.pop(key, None)
            return None
        return body


def _cache_put(key: str, body: str, ttl: float | None = None) -> None:
    """Remember a successful upstream body so a repeated request is instant."""
    lifetime = CACHE_TTL_SECONDS if ttl is None else ttl
    now = time.monotonic()
    with _CACHE_LOCK:
        for cached_key, (expires_at, _cached_body) in list(_CACHE.items()):
            if expires_at <= now:
                _CACHE.pop(cached_key, None)
        _CACHE[key] = (now + lifetime, body)


def _cache_clear() -> None:
    """Drop every cached upstream body."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _normalise_availability(raw_value: str) -> str:
    value = re.sub(r"[-_]", " ", raw_value.strip().lower())
    value = re.sub(r"\s+", " ", value)

    # Negative phrases must be checked first. "unavailable" and "not in
    # stock" otherwise contain the positive substring "available" or
    # "in stock" and could create a false restock alert.
    out_of_stock_markers = (
        "out of stock",
        "unavailable",
        "not available",
        "not in stock",
        "sem stock",
        "esgotado",
        "sold out",
    )
    in_stock_markers = (
        "in stock",
        "available",
        "disponivel",
        "em stock",
        "pre order",
        "preorder",
    )

    if any(marker in value for marker in out_of_stock_markers):
        return "out_of_stock"
    if any(marker in value for marker in in_stock_markers):
        return "in_stock"
    raise StockProxyError(f"Unrecognised availability value: {raw_value!r}")


def _parse_price(raw_value: str) -> float:
    value = raw_value.strip()
    if "," in value and "." in value:
        value = value.replace(".", "").replace(",", ".")
    elif "," in value:
        value = value.replace(",", ".")
    try:
        return float(value)
    except ValueError as exc:
        raise StockProxyError(f"Invalid price value: {raw_value!r}") from exc


def _product_handle(product_url: str) -> str:
    path = urlparse(product_url).path.rstrip("/")
    return unquote(path.rsplit("/", 1)[-1]).lower()


def _metadata_from_block(
    product_match: re.Match[str], product_block: str
) -> ProductMetadata:
    availability_match = AVAILABILITY_PATTERN.search(product_block)
    price_match = PRICE_PATTERN.search(product_block)

    if not availability_match:
        raise StockProxyError("The upstream feed did not contain availability")
    if not price_match:
        raise StockProxyError("The upstream feed did not contain a price")

    return ProductMetadata(
        name=product_match.group("name").strip(),
        url=product_match.group("url").strip(),
        price=_parse_price(price_match.group("price")),
        currency="EUR",
        availability=_normalise_availability(availability_match.group("availability")),
    )


def parse_search_feed(
    markdown: str, expected_handle: str | None = None
) -> ProductMetadata:
    """Extract the first product's price and availability from Shopkit's feed."""
    product_match = PRODUCT_PATTERN.search(markdown)
    if not product_match:
        raise StockProxyError("The upstream feed did not contain a product")

    next_product_match = PRODUCT_PATTERN.search(markdown, product_match.end())
    product_end = next_product_match.start() if next_product_match else len(markdown)
    metadata = _metadata_from_block(
        product_match, markdown[product_match.start() : product_end]
    )
    if expected_handle is not None and _product_handle(metadata.url) != (
        expected_handle.lower()
    ):
        raise StockProxyError("The upstream feed returned a different product")
    return metadata


def parse_search_products(markdown: str) -> list[ProductMetadata]:
    """Extract every complete product from a Shopkit search feed."""
    matches = list(PRODUCT_PATTERN.finditer(markdown))
    if not matches:
        raise StockProxyError("The upstream feed did not contain a product")

    products: list[ProductMetadata] = []
    errors: list[str] = []
    for index, match in enumerate(matches):
        block_end = (
            matches[index + 1].start() if index + 1 < len(matches) else len(markdown)
        )
        try:
            products.append(
                _metadata_from_block(match, markdown[match.start() : block_end])
            )
        except StockProxyError as exc:
            errors.append(str(exc))

    if not products:
        raise StockProxyError(
            "The upstream feed did not contain a complete product: " + "; ".join(errors)
        )
    return products


def render_product_html(metadata: ProductMetadata) -> str:
    """Render JSON-LD that changedetection.io's restock processor understands."""
    schema_availability = (
        "https://schema.org/InStock"
        if metadata.in_stock
        else "https://schema.org/OutOfStock"
    )
    display_availability = "in stock" if metadata.in_stock else "out of stock"
    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": metadata.name,
        "url": metadata.url,
        "offers": {
            "@type": "Offer",
            "url": metadata.url,
            "price": metadata.price,
            "priceCurrency": metadata.currency,
            "availability": schema_availability,
            "itemCondition": "https://schema.org/NewCondition",
        },
    }
    structured_data = (
        json.dumps(product, ensure_ascii=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )
    title = html.escape(metadata.name)
    product_url = html.escape(metadata.url, quote=True)
    price = f"{metadata.price:.2f}"

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<meta property="og:type" content="product">
<meta property="og:title" content="{title}">
<meta property="og:url" content="{product_url}">
<meta property="og:availability" content="{display_availability}">
<meta property="product:availability" content="{display_availability}">
<meta property="product:price:amount" content="{price}">
<meta property="product:price:currency" content="{metadata.currency}">
<script type="application/ld+json">{structured_data}</script>
</head>
<body>
<h1>{title}</h1>
<p>Price: {price} {metadata.currency}</p>
<p>Availability: {display_availability}</p>
</body>
</html>
"""


def _fetch_text(
    request: Request,
    timeout: float,
    attempts: int = 3,
    deadline: float | None = None,
) -> str:
    """Fetch a text response, retrying only transient network failures.

    Every attempt is bounded by the request deadline, so a slow upstream
    cannot make changedetection.io time out before the adapter answers.
    """
    last_error: Exception | None = None
    for attempt in range(attempts):
        attempt_timeout = _attempt_timeout(deadline, timeout)
        try:
            with urlopen(request, timeout=attempt_timeout) as response:
                raw_body = response.read(MAX_UPSTREAM_BYTES + 1)
            if len(raw_body) > MAX_UPSTREAM_BYTES:
                raise StockProxyError("The upstream feed response was too large")
            body = raw_body.decode("utf-8")
            if response.status != 200:
                raise StockProxyError(
                    f"The upstream feed returned HTTP {response.status}"
                )
            return body
        except HTTPError as exc:
            last_error = exc
            # Authentication, rate-limit, and client errors will not improve
            # by retrying. Only retry a server-side failure.
            if exc.code < 500 or exc.code >= 600:
                break
            if attempt < attempts - 1:
                time.sleep(_retry_delay(attempt, deadline))
        except (URLError, TimeoutError, OSError, UnicodeError) as exc:
            last_error = exc
            if attempt < attempts - 1:
                time.sleep(_retry_delay(attempt, deadline))

    if deadline is not None and deadline - time.monotonic() <= 0:
        raise StockProxyTimeout(
            "The adapter time budget was exhausted before the answer was ready"
        )
    raise StockProxyError(
        f"Could not fetch the upstream feed: {last_error}"
    ) from last_error


def _search_target(shop_origin: str, handle: str, cache_bust: str) -> str:
    """Build a unique feed URL so an intermediary cannot serve stale stock."""
    return (
        f"{shop_origin.rstrip('/')}/.well-known/search?"
        f"q={quote(handle)}&_watchery={quote(cache_bust)}"
    )


def _direct_search_request(target: str, canonical_host: str) -> Request:
    return Request(
        target,
        headers={
            # Shopkit otherwise redirects to the canonical store hostname, which
            # is unreliable from GitHub-hosted runners. The Host header keeps
            # the request on Shopkit's working alias while routing it to the
            # correct store.
            "Host": canonical_host,
            "X-Forwarded-Proto": "https",
            "User-Agent": USER_AGENT,
            "Accept": "text/markdown",
            "Accept-Language": "en-US,en;q=0.9",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )


def _cors_dev_search_request(target: str) -> Request:
    return Request(
        f"{CORS_DEV_ORIGIN}{target}",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/markdown",
        },
    )


def _firecrawl_search_request(target: str) -> Request:
    body = json.dumps(
        {
            "url": target,
            "formats": ["markdown"],
            # Force a live retrieval instead of using Firecrawl's two-day cache.
            "maxAge": 0,
            "storeInCache": False,
        }
    ).encode("utf-8")
    return Request(
        FIRECRAWL_SCRAPE_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )


def _jina_search_request(target: str) -> Request:
    return Request(
        f"{JINA_READER_ORIGIN}{target}",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/plain",
            # Stock transitions must never be served from Jina's cache.
            "X-No-Cache": "true",
            "X-Timeout": "45",
        },
    )


def _fetch_firecrawl_markdown(
    request: Request, timeout: float, deadline: float | None = None
) -> str:
    response = _fetch_text(request, timeout, attempts=1, deadline=deadline)
    try:
        payload = json.loads(response)
    except json.JSONDecodeError as exc:
        raise StockProxyError("Firecrawl returned invalid JSON") from exc

    if not isinstance(payload, dict):
        raise StockProxyError("Firecrawl returned an invalid response")
    if payload.get("success") is not True:
        error = str(payload.get("error") or "scrape failed")
        raise StockProxyError(f"Firecrawl scrape failed: {error[:300]}")

    data = payload.get("data")
    if not isinstance(data, dict):
        raise StockProxyError("Firecrawl returned no scrape data")
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        raise StockProxyError("Firecrawl returned no scrape metadata")
    if metadata.get("cacheState") == "hit":
        raise StockProxyError("Firecrawl returned a cached scrape")
    try:
        target_status = int(metadata.get("statusCode") or 0)
    except (TypeError, ValueError) as exc:
        raise StockProxyError("Firecrawl returned an invalid target status") from exc
    if target_status != 200:
        raise StockProxyError(
            f"Firecrawl target returned HTTP {target_status or 'unknown'}"
        )

    markdown = data.get("markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        raise StockProxyError("Firecrawl returned no markdown")
    return markdown


def _feed_providers(
    target: str,
    canonical_host: str,
    timeout: float,
    deadline: float | None = None,
    attempts: int = 2,
) -> tuple[tuple[str, Callable[[], str]], ...]:
    """Return the independent network routes for a Shopkit agent feed."""
    return (
        (
            "Shopkit",
            lambda: _fetch_text(
                _direct_search_request(target, canonical_host),
                timeout,
                attempts=attempts,
                deadline=deadline,
            ),
        ),
        (
            "cors.dev",
            lambda: _fetch_text(
                _cors_dev_search_request(target),
                timeout,
                attempts=attempts,
                deadline=deadline,
            ),
        ),
        (
            "Jina Reader",
            lambda: _fetch_text(
                _jina_search_request(target),
                timeout,
                attempts=attempts,
                deadline=deadline,
            ),
        ),
        (
            "Firecrawl",
            lambda: _fetch_firecrawl_markdown(
                _firecrawl_search_request(target),
                timeout,
                deadline=deadline,
            ),
        ),
    )


def fetch_search_feed(
    shop_origin: str,
    handle: str,
    timeout: float = UPSTREAM_ATTEMPT_SECONDS,
    canonical_host: str = DEFAULT_CANONICAL_HOST,
    deadline: float | None = None,
) -> str:
    """Fetch a fresh Shopkit feed through independent network routes."""
    if not HANDLE_PATTERN.fullmatch(handle):
        raise StockProxyError("Invalid product handle")

    cache_key = f"feed:{shop_origin}:{handle.lower()}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    # The same unique token is used for all routes in this attempt. It prevents
    # Shopkit or a reader/proxy from returning an older stock transition from
    # its cache, while the public product handle remains the only meaningful
    # query parameter.
    target = _search_target(shop_origin, handle, str(time.time_ns()))
    errors: list[str] = []

    for provider, fetch in _feed_providers(target, canonical_host, timeout, deadline):
        try:
            feed = fetch()
            # A route can occasionally return an HTTP 200 challenge page or an
            # unrelated product. Treat that as a failed route and try the next
            # independent source instead of accepting the wrong stock state.
            parse_search_feed(feed, expected_handle=handle)
            _cache_put(cache_key, feed)
            return feed
        except StockProxyTimeout:
            raise
        except StockProxyError as exc:
            errors.append(f"{provider}: {exc}")

    raise StockProxyError(
        "Could not fetch the upstream feed through any network route: "
        + "; ".join(errors)
    )


def fetch_search_products(
    shop_origin: str,
    query: str,
    timeout: float = UPSTREAM_ATTEMPT_SECONDS,
    canonical_host: str = DEFAULT_CANONICAL_HOST,
    deadline: float | None = None,
) -> list[ProductMetadata]:
    """Fetch every product matching a Shopkit brand or text query."""
    if not SEARCH_QUERY_PATTERN.fullmatch(query):
        raise StockProxyError("Invalid search query")

    cache_key = f"search:{shop_origin}:{query.lower()}"
    cached = _cache_get(cache_key)
    if cached is not None:
        products = parse_search_products(cached)
        if products:
            return products

    target = _search_target(shop_origin, query, str(time.time_ns()))
    errors: list[str] = []

    for provider, fetch in _feed_providers(
        target, canonical_host, timeout, deadline, attempts=1
    ):
        try:
            feed = fetch()
            products = parse_search_products(feed)
            _cache_put(cache_key, feed)
            return products
        except StockProxyTimeout:
            raise
        except StockProxyError as exc:
            errors.append(f"{provider}: {exc}")

    raise StockProxyError(
        "Could not fetch the upstream search results through any network route: "
        + "; ".join(errors)
    )


def _iter_json_nodes(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _iter_json_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_json_nodes(child)


def _is_product_node(node: dict[str, Any]) -> bool:
    node_type = node.get("@type")
    if isinstance(node_type, list):
        return "Product" in node_type
    return node_type == "Product"


def _offer_nodes(offers: Any) -> list[dict[str, Any]]:
    if isinstance(offers, dict):
        return [offers]
    if isinstance(offers, list):
        return [offer for offer in offers if isinstance(offer, dict)]
    return []


def _schema_value_is_in_stock(raw_value: Any) -> bool:
    value = str(raw_value).strip().lower()
    value = re.sub(r"^(?:https?:)?//schema\.org/", "", value)
    value = re.sub(r"\s+", "", value)
    return any(marker in value for marker in SCHEMA_IN_STOCK_MARKERS)


def _price_from_value(raw_value: Any) -> float:
    if isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
        return float(raw_value)
    text = str(raw_value).strip()
    if not text:
        raise StockProxyError("The product page did not contain a price")
    return _parse_price(re.sub(r"[^\d.,]", "", text))


def parse_shopify_product_html(
    html_text: str,
    *,
    expected_handle: str | None = None,
    product_url: str = "",
) -> ProductMetadata:
    """Read a single product's price and availability from Shopify JSON-LD."""
    candidates: list[dict[str, Any]] = []
    for match in JSON_LD_PATTERN.finditer(html_text):
        try:
            payload = json.loads(match.group("data").strip())
        except json.JSONDecodeError:
            continue
        candidates.extend(
            node for node in _iter_json_nodes(payload) if _is_product_node(node)
        )

    if not candidates:
        raise StockProxyError("The product page did not contain Product metadata")

    selected: dict[str, Any] | None = None
    if expected_handle is not None:
        for node in candidates:
            url = node.get("url")
            if isinstance(url, str) and (
                _product_handle(url) == expected_handle.lower()
            ):
                selected = node
                break
    if selected is None and len(candidates) == 1:
        selected = candidates[0]
    if selected is None:
        raise StockProxyError("The product page returned a different product")

    offers = _offer_nodes(selected.get("offers"))
    if not offers:
        raise StockProxyError("The product page did not contain an offer")

    availability_values = [
        offer.get("availability") for offer in offers if offer.get("availability")
    ]
    if not availability_values and selected.get("availability"):
        availability_values = [selected["availability"]]
    if not availability_values:
        raise StockProxyError("The product page did not contain availability")

    prices = [
        _price_from_value(offer["price"])
        for offer in offers
        if offer.get("price") is not None
    ]
    if not prices:
        raise StockProxyError("The product page did not contain a price")

    name = str(selected.get("name") or "").strip()
    url = str(selected.get("url") or product_url).strip()
    if not name:
        name = expected_handle or url or "Product"

    return ProductMetadata(
        name=name,
        url=url or product_url,
        price=min(prices),
        currency=str(offers[0].get("priceCurrency") or "EUR").strip() or "EUR",
        availability=(
            "in_stock"
            if any(_schema_value_is_in_stock(value) for value in availability_values)
            else "out_of_stock"
        ),
    )


def _page_request(target: str) -> Request:
    return Request(
        target,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )


def _cors_dev_page_request(target: str) -> Request:
    return Request(
        f"{CORS_DEV_ORIGIN}{target}",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
        },
    )


def _jina_html_request(target: str) -> Request:
    return Request(
        f"{JINA_READER_ORIGIN}{target}",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/plain",
            "X-Return-Format": "html",
            # Stock transitions must never be served from Jina's cache.
            "X-No-Cache": "true",
            "X-Timeout": "45",
        },
    )


def fetch_shopify_product(
    host: str,
    handle: str,
    timeout: float = UPSTREAM_ATTEMPT_SECONDS,
    deadline: float | None = None,
) -> ProductMetadata:
    """Read a Shopify product through independent network routes."""
    host = host.lower()
    if not HOST_PATTERN.fullmatch(host):
        raise StockProxyError("Invalid Shopify host")
    if not HANDLE_PATTERN.fullmatch(handle):
        raise StockProxyError("Invalid product handle")

    product_url = f"https://{host}/products/{handle}"
    cache_key = f"shopify:{host}:{handle.lower()}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return parse_shopify_product_html(
            cached,
            expected_handle=handle,
            product_url=product_url,
        )

    target = f"{product_url}?_watchery={time.time_ns()}"
    providers: tuple[tuple[str, Callable[[], str]], ...] = (
        (
            "Shopify",
            lambda: _fetch_text(
                _page_request(target), timeout, attempts=2, deadline=deadline
            ),
        ),
        (
            "cors.dev",
            lambda: _fetch_text(
                _cors_dev_page_request(target),
                timeout,
                attempts=1,
                deadline=deadline,
            ),
        ),
        (
            "Jina Reader",
            lambda: _fetch_text(
                _jina_html_request(target),
                timeout,
                attempts=1,
                deadline=deadline,
            ),
        ),
    )
    errors: list[str] = []

    for provider, fetch in providers:
        try:
            body = fetch()
            metadata = parse_shopify_product_html(
                body,
                expected_handle=handle,
                product_url=product_url,
            )
            _cache_put(cache_key, body)
            return metadata
        except StockProxyTimeout:
            raise
        except StockProxyError as exc:
            errors.append(f"{provider}: {exc}")

    raise StockProxyError(
        "Could not read the Shopify product through any network route: "
        + "; ".join(errors)
    )


WOO_PRODUCT_PATTERN = re.compile(
    r"<li class=(?P<quote>[\"'])(?P<classes>[^\"']*\btype-product\b[^\"']*)"
    r"(?P=quote)[^>]*>(?P<body>.*?)</li>",
    re.IGNORECASE | re.DOTALL,
)
WOO_TITLE_PATTERN = re.compile(
    r"<h[23][^>]*class=(?P<quote>[\"'])[^\"']*\bwoocommerce-loop-product__title\b"
    r"[^\"']*(?P=quote)[^>]*>(?P<title>.*?)</h[23]>",
    re.IGNORECASE | re.DOTALL,
)
WOO_AMOUNT_PATTERN = re.compile(
    r"<span[^>]*class=(?P<quote>[\"'])[^\"']*\bwoocommerce-Price-amount\b"
    r"[^\"']*(?P=quote)[^>]*>(?P<body>.*?)</span>",
    re.IGNORECASE | re.DOTALL,
)
HTML_TAG_PATTERN = re.compile(r"<[^>]+>")
WOO_PATH_PATTERN = re.compile(r"^[a-z0-9][a-z0-9/_-]{0,120}$")


def _woo_link(body: str) -> str:
    fallback = ""
    for match in re.finditer(r"<a\b[^>]*>", body, re.IGNORECASE):
        tag = match.group(0)
        href_match = re.search(r"href=(?P<quote>[\"'])(?P<href>[^\"']+)(?P=quote)", tag)
        if not href_match:
            continue
        href = href_match.group("href")
        if not fallback:
            fallback = href
        if "LoopProduct-link" in tag or "woocommerce-loop-product__link" in tag:
            return href
    return fallback


def _woo_price(body: str) -> tuple[float, str] | None:
    price: float | None = None
    currency = "EUR"
    for amount in WOO_AMOUNT_PATTERN.finditer(body):
        text = html.unescape(HTML_TAG_PATTERN.sub("", amount.group("body")))
        text = text.replace("\xa0", " ")
        number = re.search(r"[0-9][0-9.,]*", text)
        if not number:
            continue
        try:
            price = _parse_price(number.group(0))
        except StockProxyError:
            continue
        if "£" in text:
            currency = "GBP"
        elif "$" in text:
            currency = "USD"
    if price is None:
        return None
    return price, currency


def parse_woo_category_html(html_text: str) -> list[ProductMetadata]:
    """Read product names, prices, and stock classes from a WooCommerce grid."""
    products: list[ProductMetadata] = []
    for match in WOO_PRODUCT_PATTERN.finditer(html_text):
        classes = match.group("classes").lower().split()
        if "instock" not in classes and "outofstock" not in classes:
            continue
        body = match.group("body")
        title_match = WOO_TITLE_PATTERN.search(body)
        if not title_match:
            continue
        name = html.unescape(
            HTML_TAG_PATTERN.sub("", title_match.group("title"))
        ).strip()
        if not name:
            continue
        price_info = _woo_price(body)
        if price_info is None:
            continue
        price, currency = price_info
        products.append(
            ProductMetadata(
                name=name,
                url=_woo_link(body),
                price=price,
                currency=currency,
                availability=("in_stock" if "instock" in classes else "out_of_stock"),
            )
        )
    return products


def fetch_woo_category_page(
    host: str,
    subpath: str,
    timeout: float = UPSTREAM_ATTEMPT_SECONDS,
    deadline: float | None = None,
) -> list[ProductMetadata]:
    """Read a WooCommerce category page through independent network routes."""
    host = host.lower()
    if not HOST_PATTERN.fullmatch(host):
        raise StockProxyError("Invalid store host")
    subpath = subpath.strip("/")
    if not WOO_PATH_PATTERN.fullmatch(subpath) or ".." in subpath:
        raise StockProxyError("Invalid category path")

    cache_key = f"woo:{host}:{subpath.lower()}"
    cached = _cache_get(cache_key)
    if cached is not None:
        cached_products = parse_woo_category_html(cached)
        if cached_products:
            return cached_products

    page_url = f"https://{host}/{subpath}"
    target = f"{page_url}?_watchery={time.time_ns()}"
    providers: tuple[tuple[str, Callable[[], str]], ...] = (
        (
            "Shop",
            lambda: _fetch_text(
                _page_request(target), timeout, attempts=1, deadline=deadline
            ),
        ),
        (
            "cors.dev",
            lambda: _fetch_text(
                _cors_dev_page_request(target),
                timeout,
                attempts=1,
                deadline=deadline,
            ),
        ),
        (
            "Jina Reader",
            lambda: _fetch_text(
                _jina_html_request(target),
                timeout,
                attempts=1,
                deadline=deadline,
            ),
        ),
    )
    errors: list[str] = []

    for provider, fetch in providers:
        try:
            body = fetch()
            products = parse_woo_category_html(body)
            if not products:
                raise StockProxyError("The category page did not contain product cards")
            _cache_put(cache_key, body)
            return products
        except StockProxyTimeout:
            raise
        except StockProxyError as exc:
            errors.append(f"{provider}: {exc}")

    raise StockProxyError(
        "Could not read the WooCommerce category through any network route: "
        + "; ".join(errors)
    )


def render_product_list_html(
    title: str,
    products: list[ProductMetadata],
    *,
    only_in_stock: bool = True,
) -> str:
    """Render a stable product list for a text-diff watch.

    Only the set of in-stock products is rendered. Prices are deliberately
    omitted: these watches exist to notice stock, not to follow price changes,
    and a price in the text would turn every price update into an alert.
    """
    selected = sorted(
        (product for product in products if product.in_stock or not only_in_stock),
        key=lambda product: (product.name.casefold(), product.url),
    )
    if selected:
        lines: list[str] = []
        for product in selected:
            label = html.escape(product.name)
            if product.url:
                href = html.escape(product.url, quote=True)
                label = f'<a href="{href}">{label}</a>'
            lines.append(f"<li>{label}</li>")
        content = "<ul>\n" + "\n".join(lines) + "\n</ul>"
    else:
        content = "<p>No products in stock.</p>"

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="watchery-kind" content="product-list">
<title>{html.escape(title)}</title>
</head>
<body>
<h1>{html.escape(title)}</h1>
{content}
</body>
</html>
"""


def build_handler(
    shop_origin: str,
    canonical_host: str = DEFAULT_CANONICAL_HOST,
    budget_seconds: float = REQUEST_BUDGET_SECONDS,
) -> type[BaseHTTPRequestHandler]:
    class StockProxyHandler(BaseHTTPRequestHandler):
        server_version = "WatcheryStockProxy/1.0"

        def _send(self, status: int, body: str, content_type: str) -> None:
            payload = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _fail(self, label: str, exc: StockProxyError) -> None:
            # A timeout is reported as 504 so the watch fails fast with a
            # clear reason instead of hanging until changedetection.io gives
            # up on the request.
            status = 504 if isinstance(exc, StockProxyTimeout) else 502
            print(f"Stock proxy error for {label}: {exc}", file=sys.stderr)
            self._send(
                status,
                f"stock proxy error: {exc}\n",
                "text/plain; charset=utf-8",
            )

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/healthz":
                self._send(200, "ok\n", "text/plain; charset=utf-8")
                return

            deadline = _deadline(budget_seconds)

            match = re.fullmatch(r"/product/([^/]+)", path)
            if match:
                handle = unquote(match.group(1))
                try:
                    feed = fetch_search_feed(
                        shop_origin,
                        handle,
                        canonical_host=canonical_host,
                        deadline=deadline,
                    )
                    metadata = parse_search_feed(feed, expected_handle=handle)
                    body = render_product_html(metadata)
                except StockProxyError as exc:
                    self._fail(handle, exc)
                    return
                self._send(200, body, "text/html; charset=utf-8")
                return

            match = re.fullmatch(r"/shopify/([^/]+)/product/([^/]+)", path)
            if match:
                host = unquote(match.group(1)).lower()
                handle = unquote(match.group(2))
                try:
                    metadata = fetch_shopify_product(host, handle, deadline=deadline)
                    body = render_product_html(metadata)
                except StockProxyError as exc:
                    self._fail(f"{host}/{handle}", exc)
                    return
                self._send(200, body, "text/html; charset=utf-8")
                return

            match = re.fullmatch(r"/search/([^/]+)", path)
            if match:
                query = unquote(match.group(1)).strip().lower()
                contains = (
                    (parse_qs(parsed.query).get("contains") or [""])[0].strip().lower()
                )
                try:
                    products = fetch_search_products(
                        shop_origin,
                        query,
                        canonical_host=canonical_host,
                        deadline=deadline,
                    )
                    if contains:
                        products = [
                            product
                            for product in products
                            if contains in product.name.casefold()
                            or contains in product.url.casefold()
                        ]
                        if not products:
                            raise StockProxyError(f"No product matched {contains!r}")
                    body = render_product_list_html(
                        f"{canonical_host} — {query}", products
                    )
                except StockProxyError as exc:
                    self._fail(f"search {query}", exc)
                    return
                self._send(200, body, "text/html; charset=utf-8")
                return

            match = re.fullmatch(r"/woo/([^/]+)/page/(.+)", path)
            if match:
                host = unquote(match.group(1)).lower()
                subpath = unquote(match.group(2))
                try:
                    products = fetch_woo_category_page(host, subpath, deadline=deadline)
                    body = render_product_list_html(f"{host} — {subpath}", products)
                except StockProxyError as exc:
                    self._fail(f"{host}/{subpath}", exc)
                    return
                self._send(200, body, "text/html; charset=utf-8")
                return

            self._send(404, "not found\n", "text/plain; charset=utf-8")

        def log_message(self, message_format: str, *args: Any) -> None:
            print(
                f"Stock proxy: {self.client_address[0]} - {message_format % args}",
                file=sys.stderr,
            )

    return StockProxyHandler


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=5055, type=int)
    parser.add_argument("--shop-origin", default=DEFAULT_SHOP_ORIGIN)
    parser.add_argument("--canonical-host", default=DEFAULT_CANONICAL_HOST)
    parser.add_argument(
        "--budget-seconds",
        type=float,
        default=REQUEST_BUDGET_SECONDS,
        help=(
            "Maximum time spent on upstream requests before the adapter answers "
            "with an error. Keep this below changedetection.io's request timeout."
        ),
    )
    args = parser.parse_args()

    server = ThreadingHTTPServer(
        (args.host, args.port),
        build_handler(
            args.shop_origin.rstrip("/"),
            canonical_host=args.canonical_host,
            budget_seconds=args.budget_seconds,
        ),
    )
    print(
        f"Stock proxy listening on http://{args.host}:{args.port}",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
