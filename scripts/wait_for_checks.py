#!/usr/bin/env python3
"""Trigger changedetection.io rechecks, wait for them, and write a run report."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from watchery_common import (  # noqa: E402
    WatcheryError,
    api_from_environment,
    now_epoch,
    write_json_atomic,
)


def _markdown_escape(value: Any) -> str:
    return (
        str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")
    )


def write_summary(report: dict[str, Any]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return

    lines = [
        "## Watchery run",
        "",
        f"- Completed: `{report.get('completed_at', 'unknown')}`",
        f"- Watches: **{report.get('watch_count', 0)}**",
        f"- Changed: **{report.get('changed_count', 0)}**",
        f"- Errors: **{report.get('error_count', 0)}**",
        "",
        "| Watch | Mode | Result | Last changed | Detail |",
        "|---|---|---|---|---|",
    ]
    for watch in report.get("watches", []):
        if watch.get("error"):
            result = "Error"
        elif watch.get("changed"):
            result = "Changed"
        else:
            result = "Unchanged"
        detail = watch.get("error") or ""
        if watch.get("restock_in_stock") is not None:
            detail = f"in_stock={str(watch['restock_in_stock']).lower()}" + (
                f"; {detail}" if detail else ""
            )
        lines.append(
            "| {title} | {mode} | {result} | {changed} | {detail} |".format(
                title=_markdown_escape(watch.get("title")),
                mode=_markdown_escape(watch.get("mode")),
                result=result,
                changed=_markdown_escape(watch.get("last_changed")),
                detail=_markdown_escape(detail),
            )
        )
    lines.append("")
    Path(summary_path).write_text("\n".join(lines), encoding="utf-8")


def wait_for_checks(
    api: Any,
    state: dict[str, Any],
    timeout_seconds: int,
    poll_seconds: float = 2.0,
    settle_seconds: int = 0,
) -> dict[str, Any]:
    trigger = api.get("watch", params={"recheck_all": "1"})
    print(f"Recheck request: {trigger}")

    deadline = time.monotonic() + timeout_seconds
    pending = set(state.get("watches", {}).keys())
    timed_out = False
    system_info: dict[str, Any] = {}

    while True:
        system_info = api.get("systeminfo") or {}
        details: dict[str, dict[str, Any]] = {}
        for uuid in pending:
            details[uuid] = api.get(f"watch/{uuid}") or {}

        completed = {
            uuid
            for uuid, detail in details.items()
            if int(detail.get("check_count") or 0)
            > int(state["watches"][uuid].get("check_count_before") or 0)
        }
        pending -= completed
        checking_now = system_info.get("checking_now") or []
        queue_size = int(system_info.get("queue_size") or 0)

        if not pending and not checking_now and queue_size == 0:
            break
        if time.monotonic() >= deadline:
            timed_out = True
            break
        time.sleep(poll_seconds)

    final_details: dict[str, dict[str, Any]] = {}
    for uuid in state.get("watches", {}):
        final_details[uuid] = api.get(f"watch/{uuid}") or {}

    # changedetection.io queues a change notification immediately before it
    # increments check_count. The increment therefore proves that a delivery
    # may still be in flight, not that it has already finished.
    notification_expected = any(
        int(detail.get("last_changed") or 0)
        > int(state["watches"][uuid].get("last_changed_before") or 0)
        for uuid, detail in final_details.items()
    )
    if settle_seconds > 0 and notification_expected:
        print(f"Waiting {settle_seconds}s for queued notifications to be delivered")
        time.sleep(settle_seconds)
        # Refresh after the grace period so a delivery error is included in
        # the report and in the operational error notification.
        final_details = {
            uuid: api.get(f"watch/{uuid}") or {} for uuid in state.get("watches", {})
        }

    watches: list[dict[str, Any]] = []
    for uuid, watch_state in state.get("watches", {}).items():
        detail = final_details.get(uuid, {})
        last_changed = int(detail.get("last_changed") or 0)
        last_changed_before = int(watch_state.get("last_changed_before") or 0)

        fetch_error = detail.get("last_error")
        if fetch_error is False or fetch_error is None or fetch_error == "":
            fetch_error = None
        else:
            fetch_error = str(fetch_error)

        notification_error = detail.get("last_notification_error")
        if (
            notification_error is False
            or notification_error is None
            or notification_error == ""
        ):
            notification_error = None
        else:
            notification_error = str(notification_error)

        error_parts = []
        if fetch_error:
            error_parts.append(f"fetch: {fetch_error}")
        if notification_error:
            error_parts.append(f"notification: {notification_error}")
        error = "; ".join(error_parts) or None

        if timed_out and uuid in pending:
            timeout_error = (
                f"Timed out after {timeout_seconds} seconds waiting for this check"
            )
            error = f"{error}; {timeout_error}" if error else timeout_error

        processor_state = detail.get("processor_state_restock_diff") or {}
        watches.append(
            {
                "uuid": uuid,
                "id": watch_state.get("id"),
                "title": watch_state.get("title"),
                "url": watch_state.get("url"),
                "mode": watch_state.get("mode"),
                "changed": last_changed > last_changed_before,
                "last_changed": last_changed,
                "last_checked": detail.get("last_checked"),
                "last_successful_check": watch_state.get("last_checked_before") or 0,
                "check_count": detail.get("check_count"),
                "error": error,
                "fetch_error": fetch_error,
                "notification_error": notification_error,
                "restock_in_stock": processor_state.get("in_stock"),
                "restock_price": processor_state.get("price"),
            }
        )

    watches.sort(key=lambda item: item.get("title") or item.get("url") or "")
    error_count = sum(1 for watch in watches if watch.get("error"))
    changed_count = sum(1 for watch in watches if watch.get("changed"))

    return {
        "version": 1,
        "completed": not timed_out,
        "completed_at": now_epoch(),
        "watch_count": len(watches),
        "changed_count": changed_count,
        "error_count": error_count,
        "timed_out": timed_out,
        "pending": sorted(pending),
        "watches": watches,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--timeout", type=int, default=None)
    args = parser.parse_args()

    state = json.loads(args.state.read_text(encoding="utf-8"))
    datastore_path = Path(os.environ.get("DATASTORE_DIR", ".watchery-state/datastore"))
    api, _sensitive_values = api_from_environment(datastore_path)
    timeout_seconds = args.timeout or int(
        os.environ.get("CHECK_TIMEOUT_SECONDS", "600")
    )
    settle_seconds = int(os.environ.get("NOTIFICATION_SETTLE_SECONDS", "0"))

    report = wait_for_checks(api, state, timeout_seconds, settle_seconds=settle_seconds)
    write_json_atomic(args.report, report)
    write_json_atomic(args.report.parent / "run-complete.json", report)
    write_summary(report)

    print(
        f"Checks complete: watches={report['watch_count']}, "
        f"changed={report['changed_count']}, errors={report['error_count']}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except WatcheryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
