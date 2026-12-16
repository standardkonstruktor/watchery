#!/usr/bin/env python3
"""Synchronize config/watches.yml with changedetection.io through its API."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from watchery_common import (  # noqa: E402
    ChangedetectionApi,
    ConfigError,
    WatcheryError,
    api_from_environment,
    build_watch_payload,
    env_flag,
    load_watch_config,
    notification_urls_from_env,
    now_epoch,
    write_json_atomic,
)


def _as_epoch(value: Any) -> int:
    """Return a timestamp as an integer, treating unusable values as zero."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def sync_watches(
    api: ChangedetectionApi,
    config: dict[str, Any],
    notification_urls: list[str],
    sensitive_values: list[str],
    reset_ids: set[str] | None = None,
) -> dict[str, Any]:
    current_list = api.get("watch", sensitive_values=sensitive_values)
    if not isinstance(current_list, dict):
        raise WatcheryError("The changedetection.io watch list response was invalid")

    reset_ids = reset_ids or set()
    desired = config["watches"]
    desired_by_url = {watch["url"]: watch for watch in desired}
    current_by_url = {
        watch.get("url"): (uuid, watch)
        for uuid, watch in current_list.items()
        if isinstance(watch, dict) and watch.get("url")
    }

    baselines: dict[str, dict[str, Any]] = {}
    created = 0
    updated = 0
    deleted = 0

    for url, watch in desired_by_url.items():
        payload = build_watch_payload(watch, config["defaults"], notification_urls)
        existing = current_by_url.get(url)
        if existing and watch["id"] in reset_ids:
            # Deleting and recreating the watch starts from a fresh baseline.
            # This is how a change to the adapter's output format is deployed
            # without the format change itself looking like a page change.
            api.delete(f"watch/{existing[0]}", sensitive_values=sensitive_values)
            current_by_url.pop(url, None)
            existing = None
            deleted += 1
        if existing:
            uuid, summary = existing
            try:
                detail = api.get(f"watch/{uuid}", sensitive_values=sensitive_values)
            except WatcheryError:
                detail = summary
            baselines[uuid] = {
                "check_count": _as_epoch(detail.get("check_count")),
                "last_changed": _as_epoch(detail.get("last_changed")),
                "last_checked": _as_epoch(detail.get("last_checked")),
            }
            api.put(
                f"watch/{uuid}",
                json_body=payload,
                sensitive_values=sensitive_values,
            )
            updated += 1
        else:
            create_payload = dict(payload)
            create_payload["paused"] = True
            create_payload["notification_urls"] = []
            response = api.post(
                "watch",
                json_body=create_payload,
                sensitive_values=sensitive_values,
            )
            uuid = response.get("uuid") if isinstance(response, dict) else None
            if not uuid:
                raise WatcheryError(
                    "The changedetection.io API did not return a watch UUID"
                )
            api.put(
                f"watch/{uuid}",
                json_body=payload,
                sensitive_values=sensitive_values,
            )
            baselines[uuid] = {"check_count": 0, "last_changed": 0, "last_checked": 0}
            created += 1

    for url, (uuid, _summary) in current_by_url.items():
        if url not in desired_by_url:
            api.delete(f"watch/{uuid}", sensitive_values=sensitive_values)
            deleted += 1

    final_list = api.get("watch", sensitive_values=sensitive_values)
    if not isinstance(final_list, dict):
        raise WatcheryError("The changedetection.io watch list response was invalid")

    watch_state: dict[str, dict[str, Any]] = {}
    configured = {watch["url"]: watch for watch in desired}
    for uuid, summary in final_list.items():
        if not isinstance(summary, dict):
            continue
        url = summary.get("url")
        if url not in configured:
            continue
        detail = api.get(f"watch/{uuid}", sensitive_values=sensitive_values)
        baseline = baselines.get(
            uuid, {"check_count": 0, "last_changed": 0, "last_checked": 0}
        )
        watch_state[uuid] = {
            "id": configured[url].get("id"),
            "title": detail.get("title")
            or summary.get("title")
            or configured[url].get("id"),
            "url": url,
            "mode": configured[url].get("mode", "text"),
            "check_count_before": baseline["check_count"],
            "last_changed_before": baseline["last_changed"],
            "last_checked_before": baseline.get("last_checked", 0),
        }

    return {
        "version": 1,
        "started_at": now_epoch(),
        "created": created,
        "updated": updated,
        "deleted": deleted,
        "watches": watch_state,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--datastore", type=Path)
    parser.add_argument("--state", type=Path)
    parser.add_argument(
        "--reset-id",
        action="append",
        default=[],
        metavar="WATCH_ID",
        help=(
            "Delete and recreate this watch so it starts from a fresh baseline "
            "without notifying. May be given more than once."
        ),
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help=(
            "Validate YAML and API payload construction without contacting the service"
        ),
    )
    args = parser.parse_args()

    config = load_watch_config(args.config)
    configured_ids = {watch["id"] for watch in config["watches"]}
    unknown = sorted(set(args.reset_id) - configured_ids)
    if unknown:
        raise ConfigError("Unknown --reset-id watch id(s): " + ", ".join(unknown))
    if args.validate_only:
        for watch in config["watches"]:
            build_watch_payload(watch, config["defaults"], [])
        modes = ", ".join(
            f"{watch['id']}={watch.get('mode', 'text')}" for watch in config["watches"]
        )
        print(f"Watch configuration is valid ({modes})")
        return 0

    if not args.datastore:
        parser.error("--datastore is required unless --validate-only is used")
    if not args.state:
        parser.error("--state is required unless --validate-only is used")

    require_notifications = env_flag("REQUIRE_NOTIFICATIONS", True)
    notification_urls: list[str] = []
    sensitive_values: list[str] = []
    if require_notifications:
        notification_urls, notification_values = notification_urls_from_env()
        sensitive_values.extend(notification_values)
    else:
        print(
            "WARNING: notification secrets are absent; monitors will remain without "
            "notification destinations",
            file=sys.stderr,
        )

    api, api_sensitive_values = api_from_environment(args.datastore)
    sensitive_values.extend(api_sensitive_values)

    state = sync_watches(
        api,
        config,
        notification_urls,
        sensitive_values,
        reset_ids=set(args.reset_id),
    )
    write_json_atomic(args.state, state)
    print(
        f"Synchronized {len(state['watches'])} watch(es): "
        f"created={state['created']}, updated={state['updated']}, "
        f"deleted={state['deleted']}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except WatcheryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
