from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path

from slack_bolt import App as BoltApp
from slack_bolt.adapter.socket_mode import SocketModeHandler

from foodbot.config import default_config_path, load_config
from foodbot.cycle_manager import CycleManager
from foodbot.favorite_manager import FavoriteManager
from foodbot.restaurant_refresh import RestaurantRefreshService
from foodbot.scheduler import BotScheduler
from foodbot.selection_engine import SelectionEngine
from foodbot.slack_gateway import SlackGateway
from foodbot.state_store import StateStore
from foodbot.vote_collector import VoteCollector


class FoodBotApplication:
    def __init__(self, config_path: str | Path | None = None) -> None:
        project_root = Path(__file__).resolve().parent.parent
        resolved_path = Path(config_path) if config_path is not None else default_config_path(project_root)
        self.config = load_config(resolved_path)
        self.store = StateStore(self.config.storage)
        self.scheduler = BotScheduler(self.config.schedule.timezone)
        self.selector = SelectionEngine()
        self.slack = SlackGateway(self._require_token(self.config.slack.bot_token, "SLACK_BOT_TOKEN"))
        self.logger = logging.getLogger("foodbot.app")
        self.refresh_service = RestaurantRefreshService(self.config, self.store)
        self.favorite_manager = FavoriteManager(self.store)
        self.vote_collector = VoteCollector(self.config, self.slack)
        self.cycle_manager = CycleManager(
            config=self.config,
            store=self.store,
            slack=self.slack,
            scheduler=self.scheduler,
            selector=self.selector,
            vote_collector=self.vote_collector,
        )

        self._bolt_app = BoltApp(token=self._require_token(self.config.slack.bot_token, "SLACK_BOT_TOKEN"))
        self._register_event_handlers()
        self._app_token = self._require_token(self.config.slack.app_token, "SLACK_APP_TOKEN")

    def run(self) -> None:
        self.scheduler.start()
        if not self.config.refresh.manual_only:
            self.scheduler.schedule_monthly(
                job_id="monthly-restaurant-refresh",
                day_of_month=self.config.schedule.monthly_scrape_day_of_month,
                time_text=self.config.schedule.monthly_scrape_time,
                callback=self._run_monthly_refresh,
            )
        self.scheduler.schedule_weekly(
            job_id="weekly-lunch-selection",
            day_of_week=self.config.schedule.weekly_post_day,
            time_text=self.config.schedule.weekly_post_time,
            callback=self.cycle_manager.start_weekly_cycle,
        )
        # Safety net: reconcile stale/missed jobs periodically.
        self.scheduler.schedule_interval_minutes(
            job_id="cycle-recovery-reconcile",
            minutes=1,
            callback=self.cycle_manager.recover_jobs,
        )
        self.cycle_manager.recover_jobs()
        self._catch_up_weekly_cycle_if_needed()

        handler = SocketModeHandler(self._bolt_app, self._app_token)
        handler.start()

    def _register_event_handlers(self) -> None:
        @self._bolt_app.event("app_mention")
        def _app_mention(event: dict) -> None:
            self._handle_app_mention(event)

    def _run_monthly_refresh(self) -> None:
        try:
            restaurants = self.refresh_service.refresh()
        except Exception:
            self.logger.exception("Scheduled monthly restaurant refresh failed.")
            return
        self.logger.info(
            "Scheduled monthly restaurant refresh completed with %s exported restaurants.",
            len(restaurants),
        )

    def _catch_up_weekly_cycle_if_needed(self) -> None:
        runtime_state = self.store.load_runtime_state()
        if runtime_state.active_cycle is not None:
            return

        now = self.scheduler.now()
        scheduled_at = self._most_recent_weekly_scheduled_at(now)
        if scheduled_at is None or now < scheduled_at:
            return

        latest_accepted_at = max(
            (item.accepted_at for item in runtime_state.accepted_history),
            default=None,
        )
        if latest_accepted_at is not None and latest_accepted_at >= scheduled_at:
            return

        self.logger.info(
            "Missed weekly cycle detected for scheduled slot %s; posting catch-up poll now.",
            scheduled_at.isoformat(),
        )
        try:
            self.cycle_manager.start_weekly_cycle()
        except Exception:
            self.logger.exception("Weekly catch-up post failed.")

    def _most_recent_weekly_scheduled_at(self, reference: datetime):
        weekday_lookup = {
            "mon": 0,
            "tue": 1,
            "wed": 2,
            "thu": 3,
            "fri": 4,
            "sat": 5,
            "sun": 6,
        }
        weekday_key = self.config.schedule.weekly_post_day[:3].lower()
        target_weekday = weekday_lookup.get(weekday_key)
        if target_weekday is None:
            self.logger.warning("Unsupported weekly_post_day value: %s", self.config.schedule.weekly_post_day)
            return None

        localized_reference = reference.astimezone(self.config.schedule.tzinfo)
        days_since_target = (localized_reference.weekday() - target_weekday) % 7
        scheduled_date = localized_reference.date() - timedelta(days=days_since_target)
        scheduled_at = self.scheduler.combine_local(scheduled_date, self.config.schedule.weekly_post_time)
        if scheduled_at > localized_reference:
            scheduled_date -= timedelta(days=7)
            scheduled_at = self.scheduler.combine_local(scheduled_date, self.config.schedule.weekly_post_time)
        return scheduled_at

    def _handle_app_mention(self, event: dict) -> None:
        channel_id = event.get("channel")
        thread_ts = event.get("ts")
        if not channel_id or not thread_ts:
            return

        if self.favorite_manager.is_list_request(event.get("text", "")):
            favorites = self.favorite_manager.list_favorites()
            if favorites:
                names = "\n".join(f"- {item.restaurant_name}" for item in favorites)
                text = f"*Favourites list ({len(favorites)}):*\n{names}"
            else:
                text = "The favourites list is empty right now."
            self.slack.post_message(channel_id, text, thread_ts=thread_ts)
            return

        requested_at = self.scheduler.now()
        raw_text = event.get("text", "")
        result = self.favorite_manager.add_from_mention(
            raw_text,
            requested_at=requested_at,
            requested_by_user_id=event.get("user"),
        )
        if result.status == "added":
            text = f'*{result.restaurant_name}* has been added to the favourites list.'
        elif result.status == "already_present":
            text = f'*{result.restaurant_name}* is already on the favourites list.'
        elif result.status == "empty":
            text = "Mention me with a restaurant name to add it to the favourites list."
        else:
            lookup_result = self.refresh_service.add_suggested_restaurant(
                result.query_text or raw_text,
                refreshed_at=requested_at,
            )
            if lookup_result.status in {"added", "already_present"} and lookup_result.restaurant is not None:
                favorite_result = self.favorite_manager.add_restaurant(
                    lookup_result.restaurant,
                    requested_at=requested_at,
                    requested_by_user_id=event.get("user"),
                    source_text=result.query_text,
                )
                if favorite_result.status == "already_present":
                    text = f'*{lookup_result.restaurant.name}* is already on the favourites list.'
                elif lookup_result.status == "added":
                    text = (
                        f'*{lookup_result.restaurant.name}* was found on DoorDash and has been added to '
                        "the restaurants list and the favourites list."
                    )
                else:
                    text = f'*{lookup_result.restaurant.name}* was found on DoorDash and has been added to the favourites list.'
            elif lookup_result.status == "too_far" and lookup_result.restaurant is not None:
                text = (
                    f'I found *{lookup_result.restaurant.name}* on DoorDash, but it is '
                    f'{lookup_result.distance_miles:.1f} miles away, so I did not add it.'
                )
            elif lookup_result.status == "filtered_out" and lookup_result.restaurant is not None:
                text = (
                    f'I found *{lookup_result.restaurant.name}* on DoorDash, but it does not pass the current '
                    "restaurant filters, so I did not add it."
                )
            else:
                text = "Sorry, this restaurant is not on the list or available nearby on DoorDash."

        self.slack.post_message(channel_id, text, thread_ts=thread_ts)

    def _require_token(self, value: str | None, env_var: str) -> str:
        if not value:
            raise ValueError(f"{env_var} must be set before running the bot.")
        return value
