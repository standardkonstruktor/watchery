#!/usr/bin/env python3
"""Remove runtime credentials from the changedetection.io datastore."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from watchery_common import write_json_atomic  # noqa: E402

LIST_SECRET_KEYS = {"notification_urls", "notification_errors_urls"}
STRING_SECRET_KEYS = {
    "api_access_token",
    "rss_access_token",
    "api_key",
    "llm_api_key",
    "password",
}


def scrub_value(value: Any) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if key in LIST_SECRET_KEYS:
                result[key] = []
            elif key in STRING_SECRET_KEYS:
                result[key] = "" if isinstance(item, str) else item
            else:
                result[key] = scrub_value(item)
        return result
    if isinstance(value, list):
        return [scrub_value(item) for item in value]
    return value


def _sensitive_values(datastore_path: Path) -> list[bytes]:
    """Collect every runtime secret and the credential components derived from it."""
    values: list[bytes] = []

    def add(value: str) -> None:
        if value:
            encoded = value.encode("utf-8")
            if encoded not in values:
                values.append(encoded)

    discord_raw = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if discord_raw:
        add(discord_raw)
        parsed = urlsplit(discord_raw)
        parts = [part for part in parsed.path.split("/") if part]
        token = None
        if parsed.scheme.lower() == "discord" and len(parts) >= 2:
            token = parts[1]
        elif (
            parsed.scheme.lower() == "https"
            and parsed.hostname
            in {"discord.com", "discordapp.com", "canary.discord.com"}
            and len(parts) >= 4
            and parts[:2] == ["api", "webhooks"]
        ):
            token = parts[3]
        if token:
            add(token)
            add(unquote(token))

    ntfy_raw = os.environ.get("NTFY_TOPIC", "").strip()
    if ntfy_raw:
        add(ntfy_raw)
        parsed = urlsplit(ntfy_raw)
        if parsed.scheme.lower() in {"ntfy", "ntfys"}:
            topic = parsed.hostname or ""
        elif parsed.hostname == "ntfy.sh":
            path_parts = [part for part in parsed.path.split("/") if part]
            topic = path_parts[0] if path_parts else ""
        else:
            topic = ntfy_raw
        add(topic)

    settings_path = datastore_path / "changedetection.json"
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        token = (
            settings.get("settings", {}).get("application", {}).get("api_access_token")
        )
        if isinstance(token, str) and token:
            add(token)
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return values


def sanitize_datastore(datastore_path: Path) -> dict[str, int]:
    if not datastore_path.exists():
        return {"json_files": 0, "removed_files": 0}

    changed_files = 0
    for path in sorted(datastore_path.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Cannot sanitize JSON file {path}: {exc}") from exc
        scrubbed = scrub_value(data)
        if scrubbed != data:
            write_json_atomic(path, scrubbed)
            changed_files += 1

    removed_files = 0
    for path in (
        datastore_path / "secret.txt",
        datastore_path / "removepassword.lock",
    ):
        if path.exists():
            path.unlink()
            removed_files += 1

    notifications_path = datastore_path / "notifications"
    if notifications_path.exists():
        shutil.rmtree(notifications_path)
        removed_files += 1

    return {"json_files": changed_files, "removed_files": removed_files}


def assert_no_secrets(
    datastore_path: Path, sensitive: list[bytes] | None = None
) -> None:
    if sensitive is None:
        sensitive = _sensitive_values(datastore_path)
    if not sensitive:
        return
    for path in datastore_path.rglob("*"):
        if not path.is_file():
            continue
        try:
            content = path.read_bytes()
        except OSError:
            continue
        for secret in sensitive:
            if secret and secret in content:
                raise RuntimeError(
                    f"A runtime credential is still present in {path}; "
                    "refusing to save state"
                )


def sanitize_and_mark(datastore_path: Path, marker_path: Path) -> dict[str, int]:
    """Sanitize the datastore and create the marker only after verification."""
    marker_path.unlink(missing_ok=True)

    # Capture ephemeral credentials before scrubbing the JSON so they can still
    # be checked for in every remaining file.
    sensitive = _sensitive_values(datastore_path)
    stats = sanitize_datastore(datastore_path)
    assert_no_secrets(datastore_path, sensitive)
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text("sanitized\n", encoding="utf-8")
    return stats


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--datastore", required=True, type=Path)
    args = parser.parse_args()

    marker = args.datastore.parent / "datastore-sanitized"
    stats = sanitize_and_mark(args.datastore, marker)
    print(
        f"Sanitized datastore: changed {stats['json_files']} JSON file(s), "
        f"removed {stats['removed_files']} runtime file/directory item(s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
