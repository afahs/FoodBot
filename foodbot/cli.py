from __future__ import annotations

import argparse
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from foodbot.catalog_pipeline import DoorDashCatalogService
from foodbot.config import default_config_path, load_config
from foodbot.cycle_manager import CycleManager
from foodbot.logging_utils import configure_logging
from foodbot.models import parse_datetime
from foodbot.restaurant_refresh import RestaurantRefreshService
from foodbot.scheduler import parse_hhmm
from foodbot.selection_engine import SelectionEngine
from foodbot.slack_gateway import SlackGateway
from foodbot.state_store import StateStore
from foodbot.vote_collector import VoteCollector


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _resolve_config_path(raw_path: str | None) -> Path:
    if raw_path:
        return Path(raw_path).resolve()
    return default_config_path(_project_root())


def _load_config_and_store(config_path: Path):
    config = load_config(config_path)
    store = StateStore(config.storage)
    return config, store


def _apply_catalog_overrides(
    config,
    *,
    max_discovery_pages: int | None = None,
    max_store_pages: int | None = None,
    concurrent_store_pages: int | None = None,
) -> None:
    if max_discovery_pages is not None:
        config.catalog.max_discovery_pages = max(1, int(max_discovery_pages))
    if max_store_pages is not None:
        config.catalog.max_store_pages = max(1, int(max_store_pages))
    if concurrent_store_pages is not None:
        config.catalog.concurrent_store_pages = max(1, int(concurrent_store_pages))


def _add_location_overrides(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--address", help="Delivery address override for this run.")
    parser.add_argument("--lat", type=float, help="Latitude override for this run.")
    parser.add_argument("--lon", type=float, help="Longitude override for this run.")
    parser.add_argument("--radius-miles", type=float, help="Radius override for this run.")


def _add_catalog_run_overrides(
    parser: argparse.ArgumentParser,
    *,
    include_export_controls: bool = False,
) -> None:
    parser.add_argument(
        "--max-discovery-pages",
        type=int,
        help="Override the discovery page cap for this run.",
    )
    parser.add_argument(
        "--max-store-pages",
        type=int,
        help="Override the number of store pages fetched for this run.",
    )
    parser.add_argument(
        "--concurrent-store-pages",
        type=int,
        help="Override store page concurrency for this run.",
    )
    if include_export_controls:
        parser.add_argument(
            "--preview",
            action="store_true",
            help="Run the refresh and show counts without updating the live JSON/text exports.",
        )
        parser.add_argument(
            "--allow-partial-export",
            action="store_true",
            help="Allow capped refresh runs to overwrite the live JSON/text exports.",
        )


def _parse_manual_refreshed_at(config, raw_value: str | None) -> datetime | None:
    if not raw_value:
        return None
    try:
        parsed = parse_datetime(raw_value)
    except ValueError:
        parsed = None
    if parsed is not None:
        return parsed
    naive = datetime.fromisoformat(raw_value)
    return naive.replace(tzinfo=config.schedule.tzinfo)


def _build_catalog(
    config_path: Path,
    *,
    address: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    radius_miles: float | None = None,
    max_discovery_pages: int | None = None,
    max_store_pages: int | None = None,
    concurrent_store_pages: int | None = None,
) -> None:
    config = load_config(config_path)
    _apply_catalog_overrides(
        config,
        max_discovery_pages=max_discovery_pages,
        max_store_pages=max_store_pages,
        concurrent_store_pages=concurrent_store_pages,
    )
    service = DoorDashCatalogService(config)
    summary = service.run_snapshot(
        address=address,
        latitude=latitude,
        longitude=longitude,
        radius_miles=radius_miles,
    )
    print("DoorDash catalog snapshot complete.")
    print(f"Run ID: {summary.run_id}")
    print(f"Discovered store URLs: {summary.restaurants_discovered}")
    print(f"Parsed store pages: {summary.restaurants_parsed}")
    print(f"Upserted restaurants: {summary.restaurants_upserted}")
    print(f"SQLite catalog: {config.storage.catalog_db}")
    if summary.notes:
        print("Run notes:")
        for note in summary.notes:
            print(f"- {note}")


def _refresh_restaurants(
    config_path: Path,
    *,
    address: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    radius_miles: float | None = None,
    max_discovery_pages: int | None = None,
    max_store_pages: int | None = None,
    concurrent_store_pages: int | None = None,
    refreshed_at: str | None = None,
    preview: bool = False,
    allow_partial_export: bool = False,
) -> None:
    config, store = _load_config_and_store(config_path)
    _apply_catalog_overrides(
        config,
        max_discovery_pages=max_discovery_pages,
        max_store_pages=max_store_pages,
        concurrent_store_pages=concurrent_store_pages,
    )
    capped_run = max_discovery_pages is not None or max_store_pages is not None
    persist_outputs = not preview
    if capped_run and not allow_partial_export:
        persist_outputs = False

    service = RestaurantRefreshService(config, store)
    restaurants = service.refresh(
        address=address,
        latitude=latitude,
        longitude=longitude,
        radius_miles=radius_miles,
        refreshed_at=_parse_manual_refreshed_at(config, refreshed_at),
        persist_outputs=persist_outputs,
    )
    action = "Previewed" if not persist_outputs else "Refreshed"
    print(f"{action} {len(restaurants)} restaurants.")
    print(f"SQLite catalog: {config.storage.catalog_db}")
    if persist_outputs:
        print(f"JSON snapshot: {config.storage.restaurants_json}")
        print(f"Text export: {config.storage.restaurants_text}")
    else:
        print("Live exports unchanged.")
        if capped_run and not allow_partial_export:
            print("Capped run detected, so JSON/text outputs were left untouched.")


def _dry_run_pick(config_path: Path) -> None:
    config, store = _load_config_and_store(config_path)
    selector = SelectionEngine()
    runtime_state = store.load_runtime_state()
    _, restaurants = store.load_restaurants()
    if not restaurants:
        raise ValueError("No restaurants are loaded. Run refresh-restaurants first.")

    decision = selector.choose_weekly_poll_options(
        restaurants=restaurants,
        accepted_history=runtime_state.accepted_history,
        cooldown_size=config.selection.accepted_cooldown_size,
        favorite_restaurant_ids=[item.restaurant_id for item in store.load_favorites()],
        option_count=config.selection.weekly_option_count,
    )
    print("Next lunch poll:")
    for index, option in enumerate(decision.options, start=1):
        favorite_suffix = " [favourite]" if option.source == "favorite" else ""
        print(f"{index}. {option.restaurant.name}{favorite_suffix}")
        print(f"   DoorDash: {option.restaurant.doordash_url}")


def _diagnose_refresh(
    config_path: Path,
    *,
    address: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    radius_miles: float | None = None,
) -> None:
    config, store = _load_config_and_store(config_path)
    service = RestaurantRefreshService(config, store)
    report = service.diagnose_refresh(
        address=address,
        latitude=latitude,
        longitude=longitude,
        radius_miles=radius_miles,
    )

    print("Refresh diagnostics")
    print(f"- Discovery source: {report['discovery_source']}")
    print(f"- Discovered store URLs: {report['discovered_place_count']}")
    print(f"- Parsed store pages: {report['restaurants_parsed']}")
    print(f"- Upserted in radius: {report['restaurants_upserted']}")
    print(f"- Kept in distance pool: {report['pool_kept_count']}")
    print(f"- Kept before manual overrides: {report['pre_override_kept_count']}")
    print(f"- Final kept after manual overrides: {report['final_kept_count']}")
    print(f"- Catalog DB: {report['catalog_db']}")

    pool_exclusions = report.get("pool_exclusions", {})
    if pool_exclusions:
        print("- Pool exclusions:")
        for reason in sorted(pool_exclusions):
            print(f"  - {reason}: {pool_exclusions[reason]}")
    else:
        print("- Pool exclusions: none")

    filter_exclusions = report.get("filter_exclusions", {})
    if filter_exclusions:
        print("- Filter exclusions:")
        for reason in sorted(filter_exclusions):
            print(f"  - {reason}: {filter_exclusions[reason]}")
    else:
        print("- Filter exclusions: none")

    notes = report.get("notes", [])
    if notes:
        print("- Latest run notes:")
        for line in notes:
            print(f"  - {line}")


def _run_bot(config_path: Path) -> None:
    from foodbot.app import FoodBotApplication

    app = FoodBotApplication(config_path=config_path)
    app.run()


class _EphemeralScheduler:
    def __init__(self, timezone_name: str) -> None:
        self.timezone = ZoneInfo(timezone_name)

    def now(self) -> datetime:
        return datetime.now(self.timezone)

    def schedule_one_off(self, job_id: str, run_at: datetime, callback) -> None:
        # `trigger-now` is intentionally one-shot and does not keep a live scheduler process.
        return None

    def remove_job(self, job_id: str) -> None:
        return None

    def combine_local(self, local_date: date, time_text: str) -> datetime:
        hour, minute = parse_hhmm(time_text)
        combined = datetime.combine(local_date, time(hour=hour, minute=minute))
        return combined.replace(tzinfo=self.timezone)


def _trigger_now(config_path: Path, force: bool = False) -> None:
    config, store = _load_config_and_store(config_path)
    if not config.slack.bot_token:
        raise ValueError("SLACK_BOT_TOKEN must be set before running trigger-now.")

    scheduler = _EphemeralScheduler(config.schedule.timezone)
    slack = SlackGateway(config.slack.bot_token)
    vote_collector = VoteCollector(config, slack)
    manager = CycleManager(
        config=config,
        store=store,
        slack=slack,
        scheduler=scheduler,
        selector=SelectionEngine(),
        vote_collector=vote_collector,
    )

    pre = store.load_runtime_state()
    if pre.active_cycle is not None:
        cycle = pre.active_cycle
        if not force:
            print("An active cycle already exists. Skipping new trigger.")
            print(f"Cycle ID: {cycle.cycle_id}")
            print(f"Poll message TS: {cycle.poll_message_ts}")
            for option in cycle.poll_options:
                print(f"Option {option.option_index}: {option.restaurant_name}")
            print("Use `trigger-now --force` to close stale cycle state and post a fresh poll.")
            return

        # Force repair path for stale/incomplete state from prior runs.
        manager.finalize_cycle(cycle_id=cycle.cycle_id, force=True)
        manager.snapshot_votes(cycle_id=cycle.cycle_id, force=True)
        repaired = store.load_runtime_state()
        if repaired.active_cycle is not None:
            active = repaired.active_cycle
            print("Unable to clear existing active cycle automatically.")
            print(f"Cycle ID: {active.cycle_id}")
            print(f"Poll message TS: {active.poll_message_ts}")
            return

    manager.start_weekly_cycle()

    post = store.load_runtime_state()
    if post.active_cycle is None:
        print("No cycle was created. Check restaurant data and configuration.")
        return
    cycle = post.active_cycle
    print("Triggered weekly cycle now.")
    print(f"Cycle ID: {cycle.cycle_id}")
    print(f"Poll message TS: {cycle.poll_message_ts}")
    for option in cycle.poll_options:
        source = " [favourite]" if option.source == "favorite" else ""
        print(f"Option {option.option_index}: {option.restaurant_name}{source}")
    print(f"Poll deadline: {cycle.deadline_at.isoformat()}")


def _post_intro(config_path: Path) -> None:
    config, _ = _load_config_and_store(config_path)
    if not config.slack.bot_token:
        raise ValueError("SLACK_BOT_TOKEN must be set before running post-intro.")

    poll_emojis = config.slack.poll_vote_emojis[: config.selection.weekly_option_count]
    if len(poll_emojis) == 1:
        poll_emoji_text = f":{poll_emojis[0]}:"
    else:
        poll_emoji_text = ", ".join(f":{emoji}:" for emoji in poll_emojis[:-1])
        poll_emoji_text += f", or :{poll_emojis[-1]}:"

    intro = (
        "*FoodBot quick guide*\n"
        f"• Every week, I post a lunch poll with {config.selection.weekly_option_count} restaurant options.\n"
        f"• Vote with exactly one reaction: {poll_emoji_text}.\n"
        "• If you react to multiple poll options, your vote will not count.\n"
        "• If there is a tie, I pick randomly between the tied restaurants.\n"
        "• One option each week comes from the favourites list when one is available.\n"
        "• Mention me with a restaurant name to add it to favourites for future polls.\n"
        "• If I can't match that restaurant to the current list, I'll reply that it isn't on the list.\n"
        "• After the poll closes, I post the chosen restaurant.\n"
        f"• Then react with :{config.slack.positive_vote_emoji}: or :{config.slack.negative_vote_emoji}: before the vote snapshot time.\n"
        "• I save picks and vote snapshots for history.\n"
        "• Admin/test commands: `trigger-now` to post immediately, `run-bot` to run live scheduling."
    )
    slack = SlackGateway(config.slack.bot_token)
    ts = slack.post_message(config.slack.channel_id, intro)
    print("Posted intro message.")
    print(f"Channel: {config.slack.channel_id}")
    print(f"Message TS: {ts}")


def _send_test_message(config_path: Path, message: str | None = None) -> None:
    config, store = _load_config_and_store(config_path)
    if not config.slack.bot_token:
        raise ValueError("SLACK_BOT_TOKEN must be set before running send-test-message.")

    refreshed_at, restaurants = store.load_restaurants()
    default_message = (
        "FoodBot test message.\n"
        f"Current exported restaurants: {len(restaurants)}\n"
        f"Latest refresh: {refreshed_at.isoformat() if refreshed_at is not None else 'not yet generated'}"
    )
    slack = SlackGateway(config.slack.bot_token)
    ts = slack.post_message(config.slack.channel_id, message or default_message)
    print("Posted test message.")
    print(f"Channel: {config.slack.channel_id}")
    print(f"Message TS: {ts}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Food decision Slack bot")
    parser.add_argument(
        "--config",
        help="Path to the config JSON file. Defaults to config/config.json if present.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity for batch and bot commands.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)
    build_catalog_parser = subparsers.add_parser(
        "build-catalog",
        help="Run the monthly DoorDash browser snapshot and store results in SQLite.",
    )
    _add_location_overrides(build_catalog_parser)
    _add_catalog_run_overrides(build_catalog_parser)
    refresh_parser = subparsers.add_parser(
        "refresh-restaurants",
        help="Build the DoorDash snapshot catalog, then export the filtered list for the bot.",
    )
    _add_location_overrides(refresh_parser)
    _add_catalog_run_overrides(refresh_parser, include_export_controls=True)
    refresh_parser.add_argument(
        "--refreshed-at",
        help="Optional ISO-8601 timestamp to write into exported restaurant files instead of using now().",
    )
    diagnose_parser = subparsers.add_parser(
        "diagnose-refresh",
        help="Show snapshot, export, and filter diagnostics for the latest catalog data.",
    )
    _add_location_overrides(diagnose_parser)
    subparsers.add_parser("dry-run-pick", help="Show the next lunch poll without posting to Slack.")
    trigger_parser = subparsers.add_parser(
        "trigger-now",
        help="Post the current lunch poll to Slack immediately.",
    )
    trigger_parser.add_argument(
        "--force",
        action="store_true",
        help="Close stale active cycle state before triggering a fresh poll.",
    )
    subparsers.add_parser("post-intro", help="Post a Slack intro message explaining bot features.")
    send_test_parser = subparsers.add_parser(
        "send-test-message",
        help="Post a one-off Slack test message to the configured channel.",
    )
    send_test_parser.add_argument(
        "--message",
        help="Optional custom Slack message body. Defaults to a short status summary.",
    )
    subparsers.add_parser("run-bot", help="Run the Slack bot in Socket Mode.")
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    configure_logging(args.log_level)
    config_path = _resolve_config_path(args.config)

    if args.command == "build-catalog":
        _build_catalog(
            config_path,
            address=getattr(args, "address", None),
            latitude=getattr(args, "lat", None),
            longitude=getattr(args, "lon", None),
            radius_miles=getattr(args, "radius_miles", None),
            max_discovery_pages=getattr(args, "max_discovery_pages", None),
            max_store_pages=getattr(args, "max_store_pages", None),
            concurrent_store_pages=getattr(args, "concurrent_store_pages", None),
        )
    elif args.command == "refresh-restaurants":
        _refresh_restaurants(
            config_path,
            address=getattr(args, "address", None),
            latitude=getattr(args, "lat", None),
            longitude=getattr(args, "lon", None),
            radius_miles=getattr(args, "radius_miles", None),
            max_discovery_pages=getattr(args, "max_discovery_pages", None),
            max_store_pages=getattr(args, "max_store_pages", None),
            concurrent_store_pages=getattr(args, "concurrent_store_pages", None),
            refreshed_at=getattr(args, "refreshed_at", None),
            preview=bool(getattr(args, "preview", False)),
            allow_partial_export=bool(getattr(args, "allow_partial_export", False)),
        )
    elif args.command == "diagnose-refresh":
        _diagnose_refresh(
            config_path,
            address=getattr(args, "address", None),
            latitude=getattr(args, "lat", None),
            longitude=getattr(args, "lon", None),
            radius_miles=getattr(args, "radius_miles", None),
        )
    elif args.command == "dry-run-pick":
        _dry_run_pick(config_path)
    elif args.command == "trigger-now":
        _trigger_now(config_path, force=bool(getattr(args, "force", False)))
    elif args.command == "post-intro":
        _post_intro(config_path)
    elif args.command == "send-test-message":
        _send_test_message(config_path, message=getattr(args, "message", None))
    elif args.command == "run-bot":
        _run_bot(config_path)
    else:
        parser.error(f"Unknown command: {args.command}")


if __name__ == "__main__":
    main()
