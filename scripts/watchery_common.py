"""Shared helpers for the Watchery GitHub Actions scripts."""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import requests
import yaml

DEFAULT_API_BASE = "http://127.0.0.1:5000/api/v1"
DEFAULT_NOTIFICATION_TITLE = "Watchery: {{watch_title}} changed"
DEFAULT_NOTIFICATION_BODY = "{{diff|truncate(1000)}}\n\nOpen: {{watch_open_url}}"
DEFAULT_TIME_BETWEEN_CHECK = {
    "weeks": 0,
    "days": 0,
    "hours": 0,
    "minutes": 30,
    "seconds": 0,
}


class WatcheryError(RuntimeError):
    """Base class for expected, user-facing failures."""


class ConfigError(WatcheryError):
    """The watch configuration is invalid."""


class ApiError(WatcheryError):
    """The changedetection.io API returned an error."""


class NotificationConfigError(WatcheryError):
    """A notification secret is missing or invalid."""


def env_flag(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def write_json_atomic(path: Path, data: Any) -> None:
    """Write JSON without leaving a half-written file if the process exits."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def read_api_token(datastore_path: Path) -> str:
    settings_path = datastore_path / "changedetection.json"
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise WatcheryError(
            f"changedetection.io settings were not found at {settings_path}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise WatcheryError(f"Invalid JSON in {settings_path}: {exc}") from exc

    token = settings.get("settings", {}).get("application", {}).get("api_access_token")
    if not isinstance(token, str) or not token:
        raise WatcheryError(
            "changedetection.io did not create an API token; check its logs"
        )
    return token


def load_watch_config(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"Watch configuration not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("The watch configuration must be a YAML mapping")
    if raw.get("version") != 1:
        raise ConfigError("The watch configuration must have `version: 1`")

    watches = raw.get("watches")
    if not isinstance(watches, list) or not watches:
        raise ConfigError(
            "The watch configuration must contain a non-empty `watches` list"
        )

    defaults = raw.get("defaults", {})
    if defaults is None:
        defaults = {}
    if not isinstance(defaults, dict):
        raise ConfigError("`defaults` must be a mapping")

    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    validated: list[dict[str, Any]] = []
    for index, watch in enumerate(watches):
        if not isinstance(watch, dict):
            raise ConfigError(f"Watch at index {index} must be a mapping")
        item = copy.deepcopy(watch)
        watch_id = item.get("id")
        url = item.get("url")
        mode = item.get("mode", "text")
        if not isinstance(watch_id, str) or not watch_id.strip():
            raise ConfigError(f"Watch at index {index} needs a non-empty string `id`")
        if watch_id in seen_ids:
            raise ConfigError(f"Duplicate watch id: {watch_id}")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            raise ConfigError(f"Watch {watch_id} needs an http(s) `url`")
        if url in seen_urls:
            raise ConfigError(f"Duplicate watch URL: {url}")
        if mode not in {"text", "restock"}:
            raise ConfigError(f"Watch {watch_id} has unsupported mode: {mode}")
        fetch_backend = item.get(
            "fetch_backend", defaults.get("fetch_backend", "html_requests")
        )
        if not isinstance(fetch_backend, str) or not fetch_backend:
            raise ConfigError(f"Watch {watch_id} needs a valid `fetch_backend`")
        item["mode"] = mode
        seen_ids.add(watch_id)
        seen_urls.add(url)
        validated.append(item)

    return {"version": 1, "defaults": defaults, "watches": validated}


def _normalise_time_between_check(value: Any) -> dict[str, int]:
    result = dict(DEFAULT_TIME_BETWEEN_CHECK)
    if value is None:
        return result
    if not isinstance(value, dict):
        raise ConfigError("`time_between_check` must be a mapping")
    for key in result:
        if key not in value:
            continue
        item = value[key]
        if not isinstance(item, int) or isinstance(item, bool) or item < 0:
            raise ConfigError(
                f"`time_between_check.{key}` must be a non-negative integer"
            )
        result[key] = item
    if not any(result.values()):
        raise ConfigError(
            "`time_between_check` must contain at least one non-zero value"
        )
    return result


def build_watch_payload(
    watch: dict[str, Any],
    defaults: dict[str, Any],
    notification_urls: list[str],
) -> dict[str, Any]:
    """Translate the repository YAML into a changedetection.io API watch."""
    mode = watch.get("mode", "text")
    notification_defaults = defaults.get("notifications", {}) or {}
    notification_settings = watch.get("notifications", {}) or {}
    if not isinstance(notification_defaults, dict) or not isinstance(
        notification_settings, dict
    ):
        raise ConfigError(f"Watch {watch.get('id')} has invalid notification settings")

    default_headers = defaults.get("headers", {}) or {}
    watch_headers = watch.get("headers", {}) or {}
    if not isinstance(default_headers, dict) or not isinstance(watch_headers, dict):
        raise ConfigError(f"Watch {watch.get('id')} has invalid headers")
    headers = {**default_headers, **watch_headers}

    payload: dict[str, Any] = {
        "url": watch["url"],
        "title": watch.get("title") or watch["id"],
        "paused": False,
        "method": watch.get("method", "GET"),
        "fetch_backend": watch.get(
            "fetch_backend", defaults.get("fetch_backend", "html_requests")
        ),
        "headers": headers,
        "time_between_check": _normalise_time_between_check(
            watch.get("time_between_check", defaults.get("time_between_check"))
        ),
        "time_between_check_use_default": False,
        "processor": "restock_diff" if mode == "restock" else "text_json_diff",
        "notification_urls": notification_urls,
        "notification_title": notification_settings.get(
            "title", notification_defaults.get("title", DEFAULT_NOTIFICATION_TITLE)
        ),
        "notification_body": notification_settings.get(
            "body", notification_defaults.get("body", DEFAULT_NOTIFICATION_BODY)
        ),
        "notification_format": notification_settings.get(
            "format", notification_defaults.get("format", "text")
        ),
        "notification_muted": False,
        "notification_screenshot": False,
        "history_snapshot_max_length": 5,
        "llm_backend_profile": False,
        "trim_text_whitespace": watch.get("trim_text_whitespace", True),
        "remove_duplicate_lines": watch.get("remove_duplicate_lines", True),
        "sort_text_alphabetically": watch.get("sort_text_alphabetically", False),
        "filter_text_added": watch.get("filter_text_added", True),
        "filter_text_removed": watch.get("filter_text_removed", True),
        "filter_text_replaced": watch.get("filter_text_replaced", True),
    }

    list_fields = (
        "include_filters",
        "subtractive_selectors",
        "ignore_text",
        "trigger_text",
        "text_should_not_be_present",
        "extract_lines_containing",
        "extract_text",
        "browser_steps",
    )
    for field in list_fields:
        if field in watch:
            if not isinstance(watch[field], list):
                raise ConfigError(
                    f"Watch {watch.get('id')} field `{field}` must be a list"
                )
            payload[field] = watch[field]

    scalar_fields = (
        "link_to_open",
        "proxy",
        "body",
        "webdriver_delay",
        "webdriver_js_execute_code",
        "use_page_title_in_list",
        "pinned",
        "ignore_status_codes",
    )
    for field in scalar_fields:
        if field in watch:
            payload[field] = watch[field]

    if mode == "restock":
        restock = watch.get("restock", {}) or {}
        if not isinstance(restock, dict):
            raise ConfigError(f"Watch {watch.get('id')} `restock` must be a mapping")
        processor_config = {
            "in_stock_processing": restock.get("in_stock_processing", "in_stock_only"),
            "follow_price_changes": restock.get("follow_price_changes", False),
        }
        for field in (
            "price_change_min",
            "price_change_max",
            "price_change_threshold_percent",
        ):
            if field in restock:
                processor_config[field] = restock[field]
        payload["processor_config_restock_diff"] = processor_config

    advanced = watch.get("api", {}) or {}
    if not isinstance(advanced, dict):
        raise ConfigError(f"Watch {watch.get('id')} `api` must be a mapping")
    payload.update(advanced)

    # These are managed by Watchery and cannot be overridden accidentally.
    payload["url"] = watch["url"]
    payload["paused"] = False
    payload["notification_urls"] = notification_urls
    return payload


def _discord_apprise_url(raw_value: str) -> str:
    value = raw_value.strip()
    if not value:
        raise NotificationConfigError("DISCORD_WEBHOOK_URL is empty")

    query: dict[str, list[str]] = {}
    if value.lower().startswith("discord://"):
        parsed = urlsplit(value)
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 2:
            raise NotificationConfigError(
                "DISCORD_WEBHOOK_URL must contain a webhook ID and token"
            )
        webhook_id, webhook_token = parts[0], parts[1]
        query = parse_qs(parsed.query)
    elif value.lower().startswith("https://"):
        parsed = urlsplit(value)
        if parsed.hostname not in {
            "discord.com",
            "discordapp.com",
            "canary.discord.com",
        }:
            raise NotificationConfigError(
                "DISCORD_WEBHOOK_URL is not a Discord webhook URL"
            )
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 4 or parts[:2] != ["api", "webhooks"]:
            raise NotificationConfigError(
                "DISCORD_WEBHOOK_URL must look like https://discord.com/api/webhooks/ID/TOKEN"
            )
        webhook_id, webhook_token = parts[2], parts[3]
        query = parse_qs(parsed.query)
    else:
        raise NotificationConfigError(
            "DISCORD_WEBHOOK_URL must be a Discord webhook URL or discord://ID/TOKEN"
        )

    if not webhook_id or not webhook_token:
        raise NotificationConfigError("The Discord webhook ID and token are required")

    result = f"discord://{quote(webhook_id, safe='')}/{quote(webhook_token, safe='')}"
    thread_ids = query.get("thread_id") or []
    if thread_ids:
        result += f"?thread={quote(thread_ids[0], safe='')}"
    return result


def _ntfy_topic(raw_value: str) -> str:
    value = raw_value.strip()
    if not value:
        raise NotificationConfigError("NTFY_TOPIC is empty")

    if "://" in value:
        parsed = urlsplit(value)
        path_parts = [part for part in parsed.path.split("/") if part]
        if parsed.hostname == "ntfy.sh":
            topic = path_parts[0] if path_parts else ""
        elif parsed.scheme in {"ntfy", "ntfys"} and not path_parts:
            topic = parsed.hostname or ""
        else:
            raise NotificationConfigError(
                "NTFY_TOPIC must be a topic name or an ntfy.sh topic URL"
            )
    else:
        topic = value

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic):
        raise NotificationConfigError(
            "NTFY_TOPIC must be 1-64 letters, numbers, underscores, or hyphens"
        )
    return topic


def notification_urls_from_env() -> tuple[list[str], list[str]]:
    """Return Apprise URLs and the raw sensitive values that must be redacted."""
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

    discord_url = _discord_apprise_url(discord_raw)
    topic = _ntfy_topic(ntfy_raw)
    ntfy_url = (
        f"ntfys://{quote(topic, safe='')}"
        "?priority=high&click={{watch_open_url|urlencode}}"
    )

    sensitive_values = [discord_raw, ntfy_raw, topic]
    parsed_discord = urlsplit(discord_url)
    if parsed_discord.path:
        sensitive_values.extend(part for part in parsed_discord.path.split("/") if part)
    return [discord_url, ntfy_url], sensitive_values


def redact_text(value: str, sensitive_values: list[str]) -> str:
    redacted = value
    for secret in sensitive_values:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


class ChangedetectionApi:
    def __init__(
        self,
        api_base: str = DEFAULT_API_BASE,
        api_key: str | None = None,
        timeout: int = 30,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.session = requests.Session()

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any | None = None,
        params: dict[str, Any] | None = None,
        sensitive_values: list[str] | None = None,
    ) -> Any:
        url = f"{self.api_base}/{path.lstrip('/')}"
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        try:
            response = self.session.request(
                method,
                url,
                headers=headers,
                json=json_body,
                params=params,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise WatcheryError(
                f"API request failed for {method} {path}: {exc}"
            ) from exc

        if not response.ok:
            body = response.text or ""
            body = redact_text(body, sensitive_values or [])
            raise ApiError(
                f"changedetection.io API returned {response.status_code} for "
                f"{method} {path}: {body[:1000]}"
            )

        if not response.content:
            return None
        try:
            return response.json()
        except requests.JSONDecodeError as exc:
            raise ApiError(
                f"changedetection.io API returned invalid JSON for {method} {path}"
            ) from exc

    def get(self, path: str, **kwargs: Any) -> Any:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> Any:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> Any:
        return self.request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> Any:
        return self.request("DELETE", path, **kwargs)


def api_from_environment(datastore_path: Path) -> tuple[ChangedetectionApi, list[str]]:
    api_base = os.environ.get("CDIO_API_BASE", DEFAULT_API_BASE).rstrip("/")
    api = ChangedetectionApi(api_base=api_base, api_key=read_api_token(datastore_path))
    sensitive_values: list[str] = []
    discord_raw = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    ntfy_raw = os.environ.get("NTFY_TOPIC", "").strip()
    if discord_raw:
        sensitive_values.append(discord_raw)
    if ntfy_raw:
        sensitive_values.append(ntfy_raw)
    return api, sensitive_values


def now_epoch() -> int:
    return int(time.time())
