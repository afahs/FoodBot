from __future__ import annotations

import random
from dataclasses import dataclass
from typing import TypeVar

from foodbot.models import AcceptedPick, Restaurant

T = TypeVar("T")


@dataclass(slots=True)
class SelectionDecision:
    restaurant: Restaurant
    relaxed_recent_exclusions: int


@dataclass(slots=True)
class WeeklyPollOptionDecision:
    restaurant: Restaurant
    source: str
    relaxed_recent_exclusions: int


@dataclass(slots=True)
class WeeklyPollDecision:
    options: list[WeeklyPollOptionDecision]


class SelectionEngine:
    def __init__(self, rng: random.Random | None = None) -> None:
        self._rng = rng or random.SystemRandom()

    def choose_restaurant(
        self,
        restaurants: list[Restaurant],
        accepted_history: list[AcceptedPick],
        cooldown_size: int,
        excluded_cycle_restaurant_ids: set[str] | None = None,
    ) -> SelectionDecision:
        if not restaurants:
            raise ValueError("No restaurants are available for selection.")

        excluded_cycle_restaurant_ids = excluded_cycle_restaurant_ids or set()
        base_pool = [restaurant for restaurant in restaurants if restaurant.id not in excluded_cycle_restaurant_ids]
        if not base_pool:
            raise ValueError("Every available restaurant has already been shown in this cycle.")

        recent = accepted_history[-cooldown_size:] if cooldown_size > 0 else []
        recent_ids = [item.restaurant_id for item in recent]

        for relaxed_count in range(len(recent_ids) + 1):
            active_exclusions = set(recent_ids[relaxed_count:])
            pool = [restaurant for restaurant in base_pool if restaurant.id not in active_exclusions]
            if pool:
                chosen = self._rng.choice(pool)
                return SelectionDecision(
                    restaurant=chosen,
                    relaxed_recent_exclusions=relaxed_count,
                )

        chosen = self._rng.choice(base_pool)
        return SelectionDecision(
            restaurant=chosen,
            relaxed_recent_exclusions=len(recent_ids),
        )

    def choose_weekly_poll_options(
        self,
        restaurants: list[Restaurant],
        accepted_history: list[AcceptedPick],
        cooldown_size: int,
        favorite_restaurant_ids: list[str] | set[str] | None = None,
        option_count: int = 3,
    ) -> WeeklyPollDecision:
        if option_count < 1:
            raise ValueError("option_count must be at least 1.")
        if len(restaurants) < option_count:
            raise ValueError(f"At least {option_count} restaurants are required to create a poll.")

        favorite_ids = set(favorite_restaurant_ids or [])
        selected_options: list[WeeklyPollOptionDecision] = []
        excluded_ids: set[str] = set()

        favorite_pool = [restaurant for restaurant in restaurants if restaurant.id in favorite_ids]
        if favorite_pool:
            favorite_decision = self.choose_restaurant(
                restaurants=favorite_pool,
                accepted_history=accepted_history,
                cooldown_size=cooldown_size,
                excluded_cycle_restaurant_ids=excluded_ids,
            )
            selected_options.append(
                WeeklyPollOptionDecision(
                    restaurant=favorite_decision.restaurant,
                    source="favorite",
                    relaxed_recent_exclusions=favorite_decision.relaxed_recent_exclusions,
                )
            )
            excluded_ids.add(favorite_decision.restaurant.id)

        general_pool = restaurants
        if selected_options:
            general_pool = [restaurant for restaurant in restaurants if restaurant.id not in favorite_ids]

        while len(selected_options) < option_count:
            source = "general"
            try:
                decision = self.choose_restaurant(
                    restaurants=general_pool,
                    accepted_history=accepted_history,
                    cooldown_size=cooldown_size,
                    excluded_cycle_restaurant_ids=excluded_ids,
                )
            except ValueError:
                decision = self.choose_restaurant(
                    restaurants=restaurants,
                    accepted_history=accepted_history,
                    cooldown_size=cooldown_size,
                    excluded_cycle_restaurant_ids=excluded_ids,
                )
                source = "favorite" if decision.restaurant.id in favorite_ids else "general"

            selected_options.append(
                WeeklyPollOptionDecision(
                    restaurant=decision.restaurant,
                    source=source,
                    relaxed_recent_exclusions=decision.relaxed_recent_exclusions,
                )
            )
            excluded_ids.add(decision.restaurant.id)

        self._rng.shuffle(selected_options)
        return WeeklyPollDecision(options=selected_options)

    def pick_random_choice(self, items: list[T]) -> T:
        if not items:
            raise ValueError("At least one item is required.")
        return self._rng.choice(items)
