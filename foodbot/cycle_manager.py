from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from foodbot.config import AppConfig
from foodbot.models import AcceptedPick, ActiveCycle, PollOption, Restaurant, SelectionEvent
from foodbot.scheduler import BotScheduler
from foodbot.selection_engine import SelectionEngine, WeeklyPollDecision
from foodbot.slack_gateway import SlackGateway
from foodbot.state_store import StateStore
from foodbot.vote_collector import VoteCollector


WEEKDAY_LOOKUP = {
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}


@dataclass(slots=True)
class PollOutcome:
    winner: PollOption
    tied_options: list[PollOption]
    vote_counts: dict[int, int]
    winning_vote_count: int
    ignored_multi_vote_user_ids: list[str]
    selection_reason: str


class CycleManager:
    def __init__(
        self,
        config: AppConfig,
        store: StateStore,
        slack: SlackGateway,
        scheduler: BotScheduler,
        selector: SelectionEngine,
        vote_collector: VoteCollector,
    ) -> None:
        self.config = config
        self.store = store
        self.slack = slack
        self.scheduler = scheduler
        self.selector = selector
        self.vote_collector = vote_collector

    def start_weekly_cycle(self) -> None:
        runtime_state = self.store.load_runtime_state()
        if runtime_state.active_cycle is not None:
            return

        restaurants = self._load_restaurants()
        favorite_ids = [item.restaurant_id for item in self.store.load_favorites()]
        decision = self.selector.choose_weekly_poll_options(
            restaurants=restaurants,
            accepted_history=runtime_state.accepted_history,
            cooldown_size=self.config.selection.accepted_cooldown_size,
            favorite_restaurant_ids=favorite_ids,
            option_count=self.config.selection.weekly_option_count,
        )

        now = self.scheduler.now()
        deadline = now + timedelta(minutes=self.config.schedule.poll_window_minutes)
        cycle_id = now.strftime("%Y%m%dT%H%M%S")
        restaurant_lookup = {restaurant.id: restaurant for restaurant in restaurants}
        poll_options = self._build_poll_options(decision)
        message_ts = self.slack.post_message(
            self.config.slack.channel_id,
            self._format_poll_message(poll_options, restaurant_lookup, deadline),
        )

        cycle = ActiveCycle(
            cycle_id=cycle_id,
            started_at=now,
            deadline_at=deadline,
            channel_id=self.config.slack.channel_id,
            poll_message_ts=message_ts,
            poll_options=poll_options,
        )

        runtime_state.active_cycle = cycle
        self.store.save_runtime_state(runtime_state)

        for option in poll_options:
            self.store.append_selection_event(
                SelectionEvent(
                    event_type="poll_option_posted",
                    cycle_id=cycle_id,
                    restaurant_id=option.restaurant_id,
                    restaurant_name=option.restaurant_name,
                    timestamp=now,
                    message_ts=message_ts,
                    reason="weekly_poll",
                    option_index=option.option_index,
                    metadata={
                        "source": option.source,
                        "vote_emoji": option.vote_emoji,
                    },
                )
            )

        self.scheduler.schedule_one_off(
            self._deadline_job_id(cycle_id),
            deadline,
            lambda: self.finalize_cycle(cycle_id=cycle_id),
        )

    def finalize_cycle(self, cycle_id: str | None = None, force: bool = False) -> None:
        runtime_state = self.store.load_runtime_state()
        cycle = runtime_state.active_cycle
        if cycle is None:
            return
        if cycle_id is not None and cycle.cycle_id != cycle_id:
            return
        if cycle.final_message_ts is not None:
            return

        now = self.scheduler.now()
        if not force and now < cycle.deadline_at:
            return

        outcome = self._compute_poll_outcome(cycle)
        restaurant = self._get_restaurant_by_id(outcome.winner.restaurant_id)
        vote_due = self._next_vote_snapshot_due(now)
        final_message_ts = self.slack.post_message(
            cycle.channel_id,
            self._format_final_choice_message(restaurant, outcome, vote_due),
        )

        cycle.final_message_ts = final_message_ts
        cycle.final_restaurant_id = restaurant.id
        cycle.final_restaurant_name = restaurant.name

        runtime_state.accepted_history.append(
            AcceptedPick(
                restaurant_id=restaurant.id,
                restaurant_name=restaurant.name,
                accepted_at=now,
                cycle_id=cycle.cycle_id,
            )
        )
        if self.config.selection.accepted_cooldown_size > 0:
            runtime_state.accepted_history = runtime_state.accepted_history[
                -self.config.selection.accepted_cooldown_size :
            ]
        else:
            runtime_state.accepted_history = []

        cycle.vote_snapshot_due_at = vote_due
        runtime_state.active_cycle = cycle
        self.store.save_runtime_state(runtime_state)
        self.store.append_selection_event(
            SelectionEvent(
                event_type="poll_winner_selected",
                cycle_id=cycle.cycle_id,
                restaurant_id=restaurant.id,
                restaurant_name=restaurant.name,
                timestamp=now,
                message_ts=final_message_ts,
                reason=outcome.selection_reason,
                option_index=outcome.winner.option_index,
                metadata={
                    "winning_vote_count": outcome.winning_vote_count,
                    "vote_counts": outcome.vote_counts,
                    "tied_option_indexes": [option.option_index for option in outcome.tied_options],
                    "ignored_multi_vote_user_ids": outcome.ignored_multi_vote_user_ids,
                },
            )
        )

        self.scheduler.remove_job(self._deadline_job_id(cycle.cycle_id))
        if vote_due <= now:
            self.snapshot_votes(cycle_id=cycle.cycle_id, force=True)
        else:
            self.scheduler.schedule_one_off(
                self._vote_job_id(cycle.cycle_id),
                vote_due,
                lambda: self.snapshot_votes(cycle_id=cycle.cycle_id),
            )

    def snapshot_votes(self, cycle_id: str | None = None, force: bool = False) -> None:
        runtime_state = self.store.load_runtime_state()
        cycle = runtime_state.active_cycle
        if cycle is None:
            return
        if cycle_id is not None and cycle.cycle_id != cycle_id:
            return
        if cycle.final_message_ts is None or cycle.vote_snapshot_due_at is None:
            return

        now = self.scheduler.now()
        if not force and now < cycle.vote_snapshot_due_at:
            return

        snapshot = self.vote_collector.collect(cycle, now)
        self.store.append_vote_snapshot(snapshot)

        self.scheduler.remove_job(self._vote_job_id(cycle.cycle_id))
        runtime_state.active_cycle = None
        self.store.save_runtime_state(runtime_state)

    def recover_jobs(self) -> None:
        runtime_state = self.store.load_runtime_state()
        cycle = runtime_state.active_cycle
        if cycle is None:
            return

        now = self.scheduler.now()
        if cycle.final_message_ts is None:
            if now >= cycle.deadline_at:
                self.finalize_cycle(cycle_id=cycle.cycle_id, force=True)
            else:
                self.scheduler.schedule_one_off(
                    self._deadline_job_id(cycle.cycle_id),
                    cycle.deadline_at,
                    lambda: self.finalize_cycle(cycle_id=cycle.cycle_id),
                )
            return

        if cycle.vote_snapshot_due_at is None:
            self.finalize_cycle(cycle_id=cycle.cycle_id, force=True)
            return

        if now >= cycle.vote_snapshot_due_at:
            self.snapshot_votes(cycle_id=cycle.cycle_id, force=True)
        else:
            self.scheduler.schedule_one_off(
                self._vote_job_id(cycle.cycle_id),
                cycle.vote_snapshot_due_at,
                lambda: self.snapshot_votes(cycle_id=cycle.cycle_id),
            )

    def dry_run_pick(self) -> WeeklyPollDecision:
        runtime_state = self.store.load_runtime_state()
        restaurants = self._load_restaurants()
        favorite_ids = [item.restaurant_id for item in self.store.load_favorites()]
        return self.selector.choose_weekly_poll_options(
            restaurants=restaurants,
            accepted_history=runtime_state.accepted_history,
            cooldown_size=self.config.selection.accepted_cooldown_size,
            favorite_restaurant_ids=favorite_ids,
            option_count=self.config.selection.weekly_option_count,
        )

    def _load_restaurants(self) -> list[Restaurant]:
        _, restaurants = self.store.load_restaurants()
        if not restaurants:
            raise ValueError("No restaurants are loaded. Run refresh-restaurants first.")
        return restaurants

    def _compute_poll_outcome(self, cycle: ActiveCycle) -> PollOutcome:
        if not cycle.poll_options:
            raise ValueError("Cannot finalize a cycle without poll options.")

        reactions = self.slack.fetch_message_reactions(cycle.channel_id, cycle.poll_message_ts)
        vote_counts = {option.option_index: 0 for option in cycle.poll_options}
        votes_by_user: dict[str, set[int]] = {}

        for option in cycle.poll_options:
            for user_id in reactions.get(option.vote_emoji, set()):
                votes_by_user.setdefault(user_id, set()).add(option.option_index)

        ignored_multi_vote_user_ids: list[str] = []
        for user_id, chosen_option_indexes in votes_by_user.items():
            if len(chosen_option_indexes) != 1:
                ignored_multi_vote_user_ids.append(user_id)
                continue
            option_index = next(iter(chosen_option_indexes))
            vote_counts[option_index] += 1

        winning_vote_count = max(vote_counts.values(), default=0)
        if winning_vote_count == 0:
            tied_options = list(cycle.poll_options)
            selection_reason = "no_votes_random_pick"
        else:
            tied_options = [
                option
                for option in cycle.poll_options
                if vote_counts[option.option_index] == winning_vote_count
            ]
            selection_reason = "poll_clear_winner"
            if len(tied_options) > 1:
                selection_reason = "poll_tie_random_pick"

        winner = self.selector.pick_random_choice(tied_options)
        return PollOutcome(
            winner=winner,
            tied_options=tied_options,
            vote_counts=vote_counts,
            winning_vote_count=winning_vote_count,
            ignored_multi_vote_user_ids=sorted(ignored_multi_vote_user_ids),
            selection_reason=selection_reason,
        )

    def _build_poll_options(self, decision: WeeklyPollDecision) -> list[PollOption]:
        poll_options: list[PollOption] = []
        for index, option_decision in enumerate(decision.options, start=1):
            poll_options.append(
                PollOption(
                    option_index=index,
                    restaurant_id=option_decision.restaurant.id,
                    restaurant_name=option_decision.restaurant.name,
                    vote_emoji=self.config.slack.poll_vote_emojis[index - 1],
                    source=option_decision.source,
                )
            )
        return poll_options

    def _next_vote_snapshot_due(self, reference: datetime) -> datetime:
        weekday_key = self.config.schedule.vote_snapshot_day[:3].lower()
        target_weekday = WEEKDAY_LOOKUP.get(weekday_key)
        if target_weekday is None:
            raise ValueError(f"Unsupported vote_snapshot_day value: {self.config.schedule.vote_snapshot_day}")

        localized_reference = reference.astimezone(self.config.schedule.tzinfo)
        days_until_target = (target_weekday - localized_reference.weekday()) % 7
        scheduled_date = localized_reference.date() + timedelta(days=days_until_target)
        scheduled_at = self.scheduler.combine_local(scheduled_date, self.config.schedule.vote_snapshot_time)
        if scheduled_at <= localized_reference:
            scheduled_date += timedelta(days=7)
            scheduled_at = self.scheduler.combine_local(scheduled_date, self.config.schedule.vote_snapshot_time)
        return scheduled_at

    def _get_restaurant_by_id(self, restaurant_id: str) -> Restaurant:
        for restaurant in self._load_restaurants():
            if restaurant.id == restaurant_id:
                return restaurant
        raise KeyError(f"Restaurant not found: {restaurant_id}")

    def _format_poll_message(
        self,
        poll_options: list[PollOption],
        restaurant_lookup: dict[str, Restaurant],
        deadline_at: datetime,
    ) -> str:
        local_deadline = deadline_at.astimezone(self.config.schedule.tzinfo)
        display_hour = local_deadline.hour % 12 or 12
        deadline_text = f"{display_hour}:{local_deadline:%M %p %Z}"
        lines = [
            f"*Lunch poll:* react with one number by {deadline_text}.",
            "Use only one vote emoji. If you react to multiple options, your vote will not count.",
            "",
        ]

        favorite_option_count = 0
        for option in poll_options:
            restaurant = restaurant_lookup[option.restaurant_id]
            rating_text = (
                f"{restaurant.google_maps_rating:.1f} stars"
                if restaurant.google_maps_rating is not None
                else "Google Maps rating unavailable"
            )
            cuisine_text = restaurant.cuisine or "Unknown cuisine"
            favorite_suffix = ""
            if option.source == "favorite":
                favorite_option_count += 1
                favorite_suffix = " [favourite]"
            lines.append(
                f":{option.vote_emoji}: *{restaurant.name}*{favorite_suffix} ({rating_text}, {cuisine_text})"
            )
            lines.append(f"Order: {restaurant.doordash_url}")
            lines.append("")

        if favorite_option_count == 0:
            lines.append("No saved favourite was available this week. Mention me with a restaurant name to add one.")
        else:
            lines.append("Want to add another favourite for future weeks? Mention me with the restaurant name.")
        return "\n".join(lines).strip()

    def _format_final_choice_message(
        self,
        restaurant: Restaurant,
        outcome: PollOutcome,
        vote_due: datetime,
    ) -> str:
        local_vote_due = vote_due.astimezone(self.config.schedule.tzinfo)
        display_hour = local_vote_due.hour % 12 or 12
        vote_due_text = f"{local_vote_due:%A} {display_hour}:{local_vote_due:%M %p %Z}"
        vote_word = "vote" if outcome.winning_vote_count == 1 else "votes"

        if outcome.selection_reason == "poll_clear_winner":
            lead = f'Poll closed. *{restaurant.name}* won with {outcome.winning_vote_count} {vote_word}.'
        elif outcome.selection_reason == "poll_tie_random_pick":
            tied_names = ", ".join(option.restaurant_name for option in outcome.tied_options)
            lead = (
                f"Poll closed. There was a tie at {outcome.winning_vote_count} {vote_word} between "
                f"{tied_names}, so I picked *{restaurant.name}* randomly."
            )
        else:
            lead = f"Poll closed. No valid votes came in, so I picked *{restaurant.name}* randomly."

        if outcome.ignored_multi_vote_user_ids:
            ignored_count = len(outcome.ignored_multi_vote_user_ids)
            plural = "" if ignored_count == 1 else "s"
            lead += f" I ignored {ignored_count} multi-option vote{plural}."

        return (
            f"{lead}\n"
            f"Order: {restaurant.doordash_url}\n"
            f"React with :{self.config.slack.positive_vote_emoji}: or "
            f":{self.config.slack.negative_vote_emoji}: to show how you feel by {vote_due_text}"
        )

    def _deadline_job_id(self, cycle_id: str) -> str:
        return f"cycle:{cycle_id}:deadline"

    def _vote_job_id(self, cycle_id: str) -> str:
        return f"cycle:{cycle_id}:vote"
