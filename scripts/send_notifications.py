#!/usr/bin/env python3
"""Send operational/test notifications directly to Discord and ntfy."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime
from datetime import timezone as timezone_module
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))

from watchery_common import (  # noqa: E402
    NotificationConfigError,
    WatcheryError,
    notification_urls_from_env,
    redact_text,
)


def _discord_http_url(raw_value: str) -> str:
    value = raw_value.strip()
    if value.lower().startswith("discord://"):
        parsed = urlsplit(value)
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 2:
            raise NotificationConfigError(
                "The Discord webhook ID and token are required"
            )
        return (
            "https://discord.com/api/webhooks/"
            f"{quote(parts[0], safe='')}/{quote(parts[1], safe='')}"
        )
    parsed = urlsplit(value)
    if parsed.scheme != "https" or parsed.hostname not in {
        "discord.com",
        "discordapp.com",
        "canary.discord.com",
    }:
        raise NotificationConfigError(
            "DISCORD_WEBHOOK_URL is not a Discord webhook URL"
        )
    return value


def _ntfy_topic(raw_value: str) -> str:
    value = raw_value.strip()
    if "://" in value:
        parsed = urlsplit(value)
        path_parts = [part for part in parsed.path.split("/") if part]
        if parsed.hostname == "ntfy.sh":
            topic = path_parts[0] if path_parts else ""
        elif parsed.scheme in {"ntfy", "ntfys"} and not path_parts:
            topic = parsed.hostname or ""
        else:
            raise NotificationConfigError("NTFY_TOPIC must refer to ntfy.sh")
    else:
        topic = value
    if not topic:
        raise NotificationConfigError("The ntfy topic is required")
    return topic


def topic_fingerprint(topic: str) -> str:
    """Return a short, non-reversible identifier for a notification topic."""
    return hashlib.sha256(topic.encode("utf-8")).hexdigest()[:10]


def _response_json(response: Any) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _send_discord(
    raw_webhook: str, title: str, message: str, url: str | None
) -> dict[str, Any]:
    content = f"**{title}**\n{message}"
    if url:
        content += f"\n{url}"
    content = content[:1900]
    response = requests.post(
        _discord_http_url(raw_webhook),
        params={"wait": "true"},
        json={"content": content},
        timeout=30,
    )
    if not response.ok:
        raise WatcheryError(
            f"Discord returned HTTP {response.status_code}: {response.text[:300]}"
        )
    return _response_json(response)


def _send_ntfy(
    raw_topic: str, title: str, message: str, url: str | None
) -> dict[str, Any]:
    topic = _ntfy_topic(raw_topic)
    payload: dict[str, object] = {
        "topic": topic,
        "title": title,
        "message": message[:3500],
        "priority": 4,
        "tags": ["watch"],
    }
    if url:
        payload["click"] = url
    response = requests.post("https://ntfy.sh", json=payload, timeout=30)
    if not response.ok:
        raise WatcheryError(
            f"ntfy returned HTTP {response.status_code}: {response.text[:300]}"
        )
    return _response_json(response)


def _discord_webhook_details(raw_webhook: str) -> dict[str, Any]:
    """Look up where a webhook posts, which its message payload may omit."""
    response = requests.get(_discord_http_url(raw_webhook), timeout=30)
    if not response.ok:
        return {}
    return _response_json(response)


def send_both(
    title: str,
    message: str,
    url: str | None = None,
    *,
    describe: bool = False,
) -> None:
    discord_raw = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    ntfy_raw = os.environ.get("NTFY_TOPIC", "").strip()
    if not discord_raw or not ntfy_raw:
        missing = []
        if not discord_raw:
            missing.append("DISCORD_WEBHOOK_URL")
        if not ntfy_raw:
            missing.append("NTFY_TOPIC")
        raise NotificationConfigError(
            "Missing notification secret(s): " + ", ".join(missing)
        )

    # Use the same validation and component-level redaction as the
    # changedetection.io notification URLs. This also covers a secret supplied
    # as discord://ID/TOKEN, whose token differs from the raw secret value.
    _notification_urls, sensitive_values = notification_urls_from_env()
    failures: list[str] = []
    results: dict[str, dict[str, Any]] = {}
    for name, sender in (
        ("Discord", lambda: _send_discord(discord_raw, title, message, url)),
        ("ntfy", lambda: _send_ntfy(ntfy_raw, title, message, url)),
    ):
        try:
            details = sender()
            if not details.get("id"):
                raise WatcheryError(
                    f"{name} accepted the request but returned no message id"
                )
            results[name] = details
        except Exception as exc:  # Both channels must be attempted.
            failures.append(f"{name}: {redact_text(str(exc), sensitive_values)}")

    if "Discord" in results:
        details = results["Discord"]
        webhook = _discord_webhook_details(discord_raw) if describe else {}
        message_id = details["id"]
        channel_id = details.get("channel_id") or webhook.get("channel_id")
        guild_id = webhook.get("guild_id") or details.get("guild_id")
        print(
            f"Sent Discord notification (message_id={message_id}, "
            f"channel_id={channel_id}, guild_id={guild_id})"
        )
        if webhook:
            print(
                f"Discord webhook name={webhook.get('name')!r}, "
                f"posts to channel_id={webhook.get('channel_id')}"
            )
        if guild_id and channel_id:
            print(
                "Open it at "
                f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"
            )
        else:
            print("Discord did not report a guild id, so no jump link is available")

    if "ntfy" in results:
        topic = _ntfy_topic(ntfy_raw)
        print(
            f"Sent ntfy notification (message_id={results['ntfy']['id']}, "
            f"topic_fingerprint={topic_fingerprint(topic)}, "
            f"topic_length={len(topic)})"
        )

    if failures:
        raise WatcheryError("; ".join(failures))


def _run_url() -> str | None:
    """Return the URL of the current GitHub Actions run, when it is known."""
    server = os.environ.get("GITHUB_SERVER_URL", "").strip()
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    if not server or not repository or not run_id:
        return None
    return f"{server.rstrip('/')}/{repository.strip('/')}/actions/runs/{run_id}"


def _format_epoch(value: Any) -> str:
    """Format an epoch timestamp in Dublin time."""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return "unknown"
    if seconds <= 0:
        return "unknown"

    try:
        from zoneinfo import ZoneInfo

        timezone = ZoneInfo("Europe/Dublin")
    except Exception:  # pragma: no cover - only without a timezone database
        timezone = timezone_module.utc

    return datetime.fromtimestamp(seconds, tz=timezone).strftime("%Y-%m-%d %H:%M:%S %Z")


def report_errors(report_path: Path) -> bool:
    if not report_path.exists():
        print("No run report is available; no operational error notification was sent")
        return False
    report = json.loads(report_path.read_text(encoding="utf-8"))
    errors = [watch for watch in report.get("watches", []) if watch.get("error")]
    if not errors:
        print("The run report contains no monitor errors")
        return False

    run_url = _run_url()
    lines: list[str] = []
    if run_url:
        lines.append(f"Run: {run_url}")
    for watch in errors:
        lines.append(f"- {watch.get('title') or watch.get('url')}")
        if watch.get("url"):
            lines.append(f"  URL: {watch['url']}")
        lines.append(f"  Error: {watch['error']}")
        last_successful = watch.get("last_successful_check")
        if last_successful:
            lines.append(f"  Last successful check: {_format_epoch(last_successful)}")
        if watch.get("check_count"):
            lines.append(f"  Checks so far: {watch['check_count']}")
    message = "One or more watches failed:\n" + "\n".join(lines)
    send_both("Watchery monitor error", message[:3200], run_url)
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    did_something = False
    if args.test:
        send_both(
            "Watchery test notification",
            "Discord and ntfy are configured correctly. "
            "No website change was detected.",
            None,
            describe=True,
        )
        did_something = True
    if args.report:
        did_something = report_errors(args.report) or did_something
    if not did_something and not args.test and not args.report:
        parser.error("Choose --test and/or --report")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (WatcheryError, NotificationConfigError, requests.RequestException) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
