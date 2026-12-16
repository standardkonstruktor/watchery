#!/usr/bin/env python3
"""Pause restored watches and remove old notification URLs before startup."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from watchery_common import write_json_atomic  # noqa: E402

# changedetection.io gives up on a watch after this many seconds. The default
# of 45 seconds is shorter than a slow retailer can need, so a slow shop would
# fail the watch instead of retrying. The value is written before the
# container starts, because the service reads its settings from disk then.
CDIO_REQUEST_TIMEOUT_SECONDS = 90


def prepare_datastore(datastore_path: Path) -> tuple[int, bool]:
    datastore_path.mkdir(parents=True, exist_ok=True)
    paused_count = 0

    # Never let a notification left by an earlier run be delivered after its
    # credentials have changed, and never reuse a stale sanitizer marker.
    notifications_path = datastore_path / "notifications"
    if notifications_path.exists():
        shutil.rmtree(notifications_path)
    (datastore_path.parent / "datastore-sanitized").unlink(missing_ok=True)
    (datastore_path.parent / "container-stopped").unlink(missing_ok=True)

    for watch_path in sorted(datastore_path.glob("*/watch.json")):
        try:
            watch = json.loads(watch_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"Cannot read restored watch file {watch_path}: {exc}"
            ) from exc
        if not isinstance(watch, dict):
            raise RuntimeError(f"Restored watch file is not an object: {watch_path}")
        watch["paused"] = True
        watch["notification_urls"] = []
        write_json_atomic(watch_path, watch)
        paused_count += 1

    settings_path = datastore_path / "changedetection.json"
    settings_updated = False
    if settings_path.exists():
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        sections = settings.setdefault("settings", {})
        application = sections.setdefault("application", {})
        application["notification_urls"] = []
        application["notification_errors_urls"] = []
        application["all_paused"] = False
        application["all_muted"] = False
        application["notifications_paused"] = False
        requests_settings = sections.setdefault("requests", {})
        requests_settings["timeout"] = CDIO_REQUEST_TIMEOUT_SECONDS
        write_json_atomic(settings_path, settings)
        settings_updated = True

    return paused_count, settings_updated


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--datastore", required=True, type=Path)
    args = parser.parse_args()

    paused_count, settings_updated = prepare_datastore(args.datastore)
    print(
        f"Prepared datastore: paused {paused_count} restored watch(es); "
        f"settings updated={str(settings_updated).lower()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
