#!/usr/bin/env python3
"""Print true when the watch configuration needs the Chrome service."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from watchery_common import load_watch_config  # noqa: E402


def needs_browser(config_path: Path, force: bool = False) -> bool:
    if force:
        return True
    config = load_watch_config(config_path)
    default_backend = config["defaults"].get("fetch_backend", "")
    for watch in config["watches"]:
        backend = watch.get("fetch_backend", default_backend)
        if backend in {"html_webdriver", "playwright", "puppeteer"}:
            return True
        if backend.startswith("extra_browser_"):
            return True
        if watch.get("browser_steps"):
            return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()

    force = os.environ.get("FORCE_BROWSER", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    print("true" if needs_browser(args.config, force=force) else "false")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
