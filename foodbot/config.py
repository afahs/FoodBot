from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo


def _resolve_path(project_root: Path, raw_path: str) -> Path:
    path = Path(raw_path)
    if path.is_absolute():
        return path
    return project_root / path


def _infer_project_root(config_path: Path) -> Path:
    if config_path.parent.name.lower() == "config":
        return config_path.parent.parent
    return config_path.parent


@dataclass(slots=True)
class LocationConfig:
    name: str
    address: str | None
    latitude: float
    longitude: float
    max_distance_miles: float


@dataclass(slots=True)
class SlackConfig:
    channel_id: str
    poll_vote_emojis: list[str]
    positive_vote_emoji: str
    negative_vote_emoji: str
    bot_token: str | None
    app_token: str | None


@dataclass(slots=True)
class ScheduleConfig:
    timezone: str
    weekly_post_day: str
    weekly_post_time: str
    monthly_scrape_day_of_month: int
    monthly_scrape_time: str
    poll_window_minutes: int
    vote_snapshot_day: str
    vote_snapshot_time: str

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclass(slots=True)
class SelectionConfig:
    accepted_cooldown_size: int
    weekly_option_count: int


@dataclass(slots=True)
class FiltersConfig:
    require_doordash: bool
    require_vegetarian: bool
    minimum_vegetarian_score: float
    minimum_google_maps_rating: float | None
    max_price_tier: int | None
    excluded_cuisines: list[str]
    excluded_chains: list[str]
    exclude_cafes: bool
    exclude_ice_cream_shops: bool
    exclude_ghost_kitchens: bool
    ghost_kitchen_name_terms: list[str]
    ghost_kitchen_shared_address_threshold: int


@dataclass(slots=True)
class RefreshConfig:
    manual_only: bool
    seed_urls: list[str]
    max_crawl_pages: int
    max_lookups_per_run: int
    recheck_days: int
    archive_text_exports: bool


@dataclass(slots=True)
class StorageConfig:
    restaurants_json: Path
    restaurants_pool_json: Path
    resolver_cache_json: Path
    restaurants_text: Path
    favorites_json: Path
    runtime_state: Path
    selection_history: Path
    vote_snapshots: Path
    manual_overrides: Path
    catalog_db: Path
    catalog_artifacts_dir: Path


@dataclass(slots=True)
class CatalogConfig:
    seed_urls: list[str]
    seed_cuisines: list[str]
    max_discovery_pages: int
    max_store_pages: int | None
    discovery_scroll_rounds: int
    discovery_scroll_pause_ms: int
    page_timeout_ms: int
    settle_timeout_ms: int
    concurrent_store_pages: int
    min_delay_seconds: float
    max_delay_seconds: float
    retry_attempts: int
    retry_backoff_seconds: float
    retry_backoff_multiplier: float
    browser_executable_path: str | None
    headless: bool
    attempt_exact_address_context: bool
    write_html_artifacts: bool


@dataclass(slots=True)
class AppConfig:
    project_root: Path
    location: LocationConfig
    slack: SlackConfig
    schedule: ScheduleConfig
    selection: SelectionConfig
    filters: FiltersConfig
    refresh: RefreshConfig
    storage: StorageConfig
    catalog: CatalogConfig


def load_config(config_path: str | Path) -> AppConfig:
    path = Path(config_path).resolve()
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    payload = json.loads(path.read_text(encoding="utf-8"))
    project_root = _infer_project_root(path)

    storage_payload = payload["storage"]
    storage = StorageConfig(
        restaurants_json=_resolve_path(project_root, storage_payload["restaurants_json"]),
        restaurants_pool_json=_resolve_path(
            project_root,
            storage_payload.get("restaurants_pool_json", "data/restaurants_pool.json"),
        ),
        resolver_cache_json=_resolve_path(
            project_root,
            storage_payload.get("resolver_cache_json", "data/resolver_cache.json"),
        ),
        restaurants_text=_resolve_path(project_root, storage_payload["restaurants_text"]),
        favorites_json=_resolve_path(project_root, storage_payload.get("favorites_json", "data/favorites.json")),
        runtime_state=_resolve_path(project_root, storage_payload["runtime_state"]),
        selection_history=_resolve_path(project_root, storage_payload["selection_history"]),
        vote_snapshots=_resolve_path(project_root, storage_payload["vote_snapshots"]),
        manual_overrides=_resolve_path(project_root, storage_payload["manual_overrides"]),
        catalog_db=_resolve_path(project_root, storage_payload.get("catalog_db", "data/doordash_catalog.sqlite3")),
        catalog_artifacts_dir=_resolve_path(
            project_root,
            storage_payload.get("catalog_artifacts_dir", "data/catalog_artifacts"),
        ),
    )
    schedule_payload = payload["schedule"]
    catalog_payload = payload.get("catalog", {})
    slack_payload = payload["slack"]
    selection_payload = payload["selection"]
    poll_vote_emojis = [str(item) for item in slack_payload.get("poll_vote_emojis", ["one", "two", "three"])]
    if not poll_vote_emojis:
        raise ValueError("slack.poll_vote_emojis must contain at least one emoji name.")

    weekly_option_count = int(selection_payload.get("weekly_option_count", len(poll_vote_emojis)))
    if weekly_option_count < 1:
        raise ValueError("selection.weekly_option_count must be at least 1.")
    if len(poll_vote_emojis) < weekly_option_count:
        raise ValueError("slack.poll_vote_emojis must provide at least weekly_option_count emojis.")

    poll_window_minutes = schedule_payload.get("poll_window_minutes")
    if poll_window_minutes is None:
        poll_window_minutes = schedule_payload["reroll_window_minutes"]

    return AppConfig(
        project_root=project_root,
        location=LocationConfig(
            name=payload["location"]["name"],
            address=payload["location"].get("address"),
            latitude=payload["location"]["latitude"],
            longitude=payload["location"]["longitude"],
            max_distance_miles=payload["location"]["max_distance_miles"],
        ),
        slack=SlackConfig(
            channel_id=slack_payload["channel_id"],
            poll_vote_emojis=poll_vote_emojis,
            positive_vote_emoji=slack_payload.get("positive_vote_emoji", "+1"),
            negative_vote_emoji=slack_payload.get("negative_vote_emoji", "-1"),
            bot_token=os.getenv("SLACK_BOT_TOKEN"),
            app_token=os.getenv("SLACK_APP_TOKEN"),
        ),
        schedule=ScheduleConfig(
            timezone=schedule_payload["timezone"],
            weekly_post_day=schedule_payload["weekly_post_day"],
            weekly_post_time=schedule_payload["weekly_post_time"],
            monthly_scrape_day_of_month=max(
                1,
                min(31, int(schedule_payload.get("monthly_scrape_day_of_month", 1))),
            ),
            monthly_scrape_time=schedule_payload.get("monthly_scrape_time", "03:00"),
            poll_window_minutes=int(poll_window_minutes),
            vote_snapshot_day=schedule_payload["vote_snapshot_day"],
            vote_snapshot_time=schedule_payload["vote_snapshot_time"],
        ),
        selection=SelectionConfig(
            accepted_cooldown_size=int(selection_payload["accepted_cooldown_size"]),
            weekly_option_count=weekly_option_count,
        ),
        filters=FiltersConfig(
            require_doordash=payload["filters"]["require_doordash"],
            require_vegetarian=payload["filters"]["require_vegetarian"],
            minimum_vegetarian_score=float(payload["filters"].get("minimum_vegetarian_score", 0.35)),
            minimum_google_maps_rating=(
                float(payload["filters"]["minimum_google_maps_rating"])
                if payload["filters"].get("minimum_google_maps_rating") is not None
                else 3.0
            ),
            max_price_tier=payload["filters"]["max_price_tier"],
            excluded_cuisines=list(payload["filters"]["excluded_cuisines"]),
            excluded_chains=list(payload["filters"]["excluded_chains"]),
            exclude_cafes=bool(payload["filters"].get("exclude_cafes", False)),
            exclude_ice_cream_shops=bool(payload["filters"].get("exclude_ice_cream_shops", False)),
            exclude_ghost_kitchens=bool(payload["filters"].get("exclude_ghost_kitchens", False)),
            ghost_kitchen_name_terms=list(
                payload["filters"].get(
                    "ghost_kitchen_name_terms",
                    [
                        "burger den",
                        "thrive protein bowls",
                        "xenia",
                        "umami express",
                        "f#ck carbs",
                        "f#ck gluten",
                        "tender shack",
                        "cosmic wings",
                        "mrbeast burger",
                        "pardon my cheesesteak",
                        "wow bao",
                        "the meltdown",
                        "melt down",
                        "banda burrito",
                    ],
                )
            ),
            ghost_kitchen_shared_address_threshold=max(
                2,
                int(payload["filters"].get("ghost_kitchen_shared_address_threshold", 5)),
            ),
        ),
        refresh=RefreshConfig(
            manual_only=payload["refresh"].get("manual_only", True),
            seed_urls=payload["refresh"].get("seed_urls", []),
            max_crawl_pages=payload["refresh"].get("max_crawl_pages", 250),
            max_lookups_per_run=payload["refresh"].get("max_lookups_per_run", 40),
            recheck_days=payload["refresh"].get("recheck_days", 30),
            archive_text_exports=payload["refresh"].get("archive_text_exports", True),
        ),
        storage=storage,
        catalog=CatalogConfig(
            seed_urls=list(catalog_payload.get("seed_urls", [])),
            seed_cuisines=list(
                catalog_payload.get(
                    "seed_cuisines",
                    [
                        "vegetarian",
                        "vegan",
                        "indian",
                        "thai",
                        "mediterranean",
                        "mexican",
                        "chinese",
                        "japanese",
                        "pizza",
                        "sandwich",
                    ],
                )
            ),
            max_discovery_pages=int(catalog_payload.get("max_discovery_pages", 24)),
            max_store_pages=(
                int(catalog_payload["max_store_pages"])
                if catalog_payload.get("max_store_pages") is not None
                else None
            ),
            discovery_scroll_rounds=int(catalog_payload.get("discovery_scroll_rounds", 14)),
            discovery_scroll_pause_ms=int(catalog_payload.get("discovery_scroll_pause_ms", 1500)),
            page_timeout_ms=int(catalog_payload.get("page_timeout_ms", 90000)),
            settle_timeout_ms=int(catalog_payload.get("settle_timeout_ms", 5000)),
            concurrent_store_pages=max(1, int(catalog_payload.get("concurrent_store_pages", 1))),
            min_delay_seconds=float(catalog_payload.get("min_delay_seconds", 1.5)),
            max_delay_seconds=float(catalog_payload.get("max_delay_seconds", 3.5)),
            retry_attempts=max(1, int(catalog_payload.get("retry_attempts", 4))),
            retry_backoff_seconds=float(catalog_payload.get("retry_backoff_seconds", 2.0)),
            retry_backoff_multiplier=float(catalog_payload.get("retry_backoff_multiplier", 2.0)),
            browser_executable_path=catalog_payload.get("browser_executable_path"),
            headless=bool(catalog_payload.get("headless", True)),
            attempt_exact_address_context=bool(catalog_payload.get("attempt_exact_address_context", True)),
            write_html_artifacts=bool(catalog_payload.get("write_html_artifacts", True)),
        ),
    )


def default_config_path(project_root: str | Path) -> Path:
    root = Path(project_root).resolve()
    preferred = root / "config" / "config.json"
    if preferred.exists():
        return preferred
    return root / "config" / "config.example.json"
