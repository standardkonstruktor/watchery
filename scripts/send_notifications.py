#!/usr/bin/env python3
"""Send operational/test notifications directly to Discord and ntfy."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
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


def _send_discord(raw_webhook: str, title: str, message: str, url: str | None) -> None:
    content = f"**{title}**\n{message}"
    if url:
        content += f"\n{url}"
    content = content[:1900]
    response = requests.post(
        _discord_http_url(raw_webhook),
        json={"content": content},
        timeout=30,
    )
    if not response.ok:
        raise WatcheryError(
            f"Discord returned HTTP {response.status_code}: {response.text[:300]}"
        )


def _send_ntfy(raw_topic: str, title: str, message: str, url: str | None) -> None:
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


def send_both(title: str, message: str, url: str | None = None) -> None:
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
    for name, sender in (
        ("Discord", lambda: _send_discord(discord_raw, title, message, url)),
        ("ntfy", lambda: _send_ntfy(ntfy_raw, title, message, url)),
    ):
        try:
            sender()
            print(f"Sent {name} notification")
        except Exception as exc:  # Both channels must be attempted.
            failures.append(f"{name}: {redact_text(str(exc), sensitive_values)}")
    if failures:
        raise WatcheryError("; ".join(failures))


def report_errors(report_path: Path) -> bool:
    if not report_path.exists():
        print("No run report is available; no operational error notification was sent")
        return False
    report = json.loads(report_path.read_text(encoding="utf-8"))
    errors = [watch for watch in report.get("watches", []) if watch.get("error")]
    if not errors:
        print("The run report contains no monitor errors")
        return False

    lines = []
    for watch in errors:
        lines.append(f"- {watch.get('title') or watch.get('url')}: {watch['error']}")
    message = "One or more watches failed:\n" + "\n".join(lines)
    send_both("Watchery monitor error", message[:3200], None)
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
