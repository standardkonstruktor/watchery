#!/usr/bin/env python3
"""Exit non-zero when the latest monitor report contains watch errors."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()

    report = json.loads(args.report.read_text(encoding="utf-8"))
    errors = [watch for watch in report.get("watches", []) if watch.get("error")]
    if errors:
        print("Monitor errors:")
        for watch in errors:
            print(f"- {watch.get('title') or watch.get('url')}: {watch['error']}")
        return 1
    print("No monitor errors were reported")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
