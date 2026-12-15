#!/usr/bin/env python3
"""Adapt Shopkit's agent search feed into product metadata for restock checks."""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlparse
from urllib.request import Request, urlopen

DEFAULT_SHOP_ORIGIN = "https://ursinho-a-galope.shopk.it"
DEFAULT_CANONICAL_HOST = "loja.ursinhoagalope.pt"
CORS_DEV_ORIGIN = "https://proxy.cors.dev/"
FIRECRAWL_SCRAPE_URL = "https://api.firecrawl.dev/v2/scrape"
JINA_READER_ORIGIN = "https://r.jina.ai/"
MAX_UPSTREAM_BYTES = 2 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
)
HANDLE_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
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


def parse_search_feed(
    markdown: str, expected_handle: str | None = None
) -> ProductMetadata:
    """Extract the first product's price and availability from Shopkit's feed."""
    product_match = PRODUCT_PATTERN.search(markdown)
    if not product_match:
        raise StockProxyError("The upstream feed did not contain a product")

    next_product_match = PRODUCT_PATTERN.search(markdown, product_match.end())
    product_end = next_product_match.start() if next_product_match else len(markdown)
    product_block = markdown[product_match.start() : product_end]
    availability_match = AVAILABILITY_PATTERN.search(product_block)
    price_match = PRICE_PATTERN.search(product_block)

    if not availability_match:
        raise StockProxyError("The upstream feed did not contain availability")
    if not price_match:
        raise StockProxyError("The upstream feed did not contain a price")

    metadata = ProductMetadata(
        name=product_match.group("name").strip(),
        url=product_match.group("url").strip(),
        price=_parse_price(price_match.group("price")),
        currency="EUR",
        availability=_normalise_availability(availability_match.group("availability")),
    )
    if expected_handle is not None and _product_handle(metadata.url) != (
        expected_handle.lower()
    ):
        raise StockProxyError("The upstream feed returned a different product")
    return metadata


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


def _fetch_text(request: Request, timeout: int, attempts: int = 3) -> str:
    """Fetch a text response, retrying only transient network failures."""
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            with urlopen(request, timeout=timeout) as response:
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
                time.sleep(attempt + 1)
        except (URLError, TimeoutError, OSError, UnicodeError) as exc:
            last_error = exc
            if attempt < attempts - 1:
                time.sleep(attempt + 1)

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


def _fetch_firecrawl_markdown(request: Request, timeout: int) -> str:
    response = _fetch_text(request, timeout, attempts=1)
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


def fetch_search_feed(
    shop_origin: str,
    handle: str,
    timeout: int = 30,
    canonical_host: str = DEFAULT_CANONICAL_HOST,
) -> str:
    """Fetch a fresh Shopkit feed through independent network routes."""
    if not HANDLE_PATTERN.fullmatch(handle):
        raise StockProxyError("Invalid product handle")

    # The same unique token is used for all routes in this attempt. It prevents
    # Shopkit or a reader/proxy from returning an older stock transition from
    # its cache, while the public product handle remains the only meaningful
    # query parameter.
    target = _search_target(shop_origin, handle, str(time.time_ns()))
    providers = (
        (
            "Shopkit",
            lambda: _fetch_text(
                _direct_search_request(target, canonical_host),
                timeout,
                attempts=2,
            ),
        ),
        (
            "cors.dev",
            lambda: _fetch_text(
                _cors_dev_search_request(target),
                timeout,
                attempts=2,
            ),
        ),
        (
            "Jina Reader",
            lambda: _fetch_text(
                _jina_search_request(target),
                timeout,
                attempts=2,
            ),
        ),
        (
            "Firecrawl",
            lambda: _fetch_firecrawl_markdown(
                _firecrawl_search_request(target),
                timeout,
            ),
        ),
    )
    errors: list[str] = []

    for provider, fetch in providers:
        try:
            feed = fetch()
            # A route can occasionally return an HTTP 200 challenge page or an
            # unrelated product. Treat that as a failed route and try the next
            # independent source instead of accepting the wrong stock state.
            parse_search_feed(feed, expected_handle=handle)
            return feed
        except StockProxyError as exc:
            errors.append(f"{provider}: {exc}")

    raise StockProxyError(
        "Could not fetch the upstream feed through any network route: "
        + "; ".join(errors)
    )


def build_handler(
    shop_origin: str,
    canonical_host: str = DEFAULT_CANONICAL_HOST,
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

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            path = urlparse(self.path).path
            if path == "/healthz":
                self._send(200, "ok\n", "text/plain; charset=utf-8")
                return

            match = re.fullmatch(r"/product/([^/]+)", path)
            if not match:
                self._send(404, "not found\n", "text/plain; charset=utf-8")
                return

            handle = unquote(match.group(1))
            try:
                feed = fetch_search_feed(
                    shop_origin,
                    handle,
                    canonical_host=canonical_host,
                )
                metadata = parse_search_feed(feed, expected_handle=handle)
                body = render_product_html(metadata)
            except StockProxyError as exc:
                print(f"Stock proxy error for {handle}: {exc}", file=sys.stderr)
                self._send(
                    502,
                    f"stock proxy error: {exc}\n",
                    "text/plain; charset=utf-8",
                )
                return

            self._send(200, body, "text/html; charset=utf-8")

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
    args = parser.parse_args()

    server = ThreadingHTTPServer(
        (args.host, args.port),
        build_handler(
            args.shop_origin.rstrip("/"),
            canonical_host=args.canonical_host,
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
