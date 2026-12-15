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
JINA_READER_ORIGIN = "https://r.jina.ai/"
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

    in_stock_markers = (
        "in stock",
        "available",
        "disponivel",
        "em stock",
        "pre order",
        "preorder",
    )
    out_of_stock_markers = (
        "out of stock",
        "unavailable",
        "not available",
        "sem stock",
        "esgotado",
        "sold out",
    )

    if any(marker in value for marker in in_stock_markers):
        return "in_stock"
    if any(marker in value for marker in out_of_stock_markers):
        return "out_of_stock"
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


def parse_search_feed(markdown: str) -> ProductMetadata:
    """Extract the first product's price and availability from Shopkit's feed."""
    product_match = PRODUCT_PATTERN.search(markdown)
    availability_match = AVAILABILITY_PATTERN.search(markdown)
    price_match = PRICE_PATTERN.search(markdown)

    if not product_match:
        raise StockProxyError("The upstream feed did not contain a product")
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
    structured_data = json.dumps(product, ensure_ascii=False)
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
    """Fetch a text response, retrying transient network failures."""
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            with urlopen(request, timeout=timeout) as response:
                body = response.read().decode("utf-8")
            if response.status != 200:
                raise StockProxyError(
                    f"The upstream feed returned HTTP {response.status}"
                )
            return body
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt < attempts - 1:
                time.sleep(attempt + 1)

    raise StockProxyError(
        f"Could not fetch the upstream feed: {last_error}"
    ) from last_error


def _direct_search_request(
    shop_origin: str,
    handle: str,
    canonical_host: str,
) -> Request:
    url = f"{shop_origin.rstrip('/')}/.well-known/search?q={quote(handle)}"
    return Request(
        url,
        headers={
            # Shopkit otherwise redirects to the canonical store hostname, which
            # is unreliable from GitHub's Azure-hosted runners. The Host header
            # keeps the request on Shopkit's working alias while routing it to
            # the correct store.
            "Host": canonical_host,
            "X-Forwarded-Proto": "https",
            "User-Agent": USER_AGENT,
            "Accept": "text/markdown",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )


def _jina_search_request(shop_origin: str, handle: str) -> Request:
    target = f"{shop_origin.rstrip('/')}/.well-known/search?q={quote(handle)}"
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


def fetch_search_feed(
    shop_origin: str,
    handle: str,
    timeout: int = 30,
    canonical_host: str = DEFAULT_CANONICAL_HOST,
) -> str:
    """Fetch Shopkit's product search feed directly or through Jina Reader."""
    if not HANDLE_PATTERN.fullmatch(handle):
        raise StockProxyError("Invalid product handle")

    requests_to_try = (
        _direct_search_request(shop_origin, handle, canonical_host),
        _jina_search_request(shop_origin, handle),
    )
    errors: list[str] = []

    for request in requests_to_try:
        try:
            return _fetch_text(request, timeout)
        except StockProxyError as exc:
            errors.append(str(exc))

    raise StockProxyError(
        "Could not fetch the upstream feed directly or through Jina Reader: "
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
                metadata = parse_search_feed(feed)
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
