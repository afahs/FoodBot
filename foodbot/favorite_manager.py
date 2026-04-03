from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher

from foodbot.models import FavoriteEntry, Restaurant
from foodbot.state_store import StateStore


@dataclass(slots=True)
class FavoriteAddResult:
    status: str
    restaurant_name: str | None = None
    restaurant_id: str | None = None
    query_text: str | None = None


class FavoriteManager:
    def __init__(self, store: StateStore) -> None:
        self.store = store

    def is_list_request(self, raw_text: str) -> bool:
        cleaned = self._clean_mention_text(raw_text)
        if not cleaned:
            return False
        return bool(
            re.fullmatch(
                r"(?:please\s+)?(?:list|show)\s+(?:the\s+)?favou?rites?(?:\s+please)?",
                cleaned,
                flags=re.IGNORECASE,
            )
        )

    def list_favorites(self) -> list[FavoriteEntry]:
        favorites = self.store.load_favorites()
        return sorted(favorites, key=lambda item: (item.restaurant_name.casefold(), item.restaurant_id))

    def add_from_mention(
        self,
        raw_text: str,
        *,
        requested_at: datetime,
        requested_by_user_id: str | None = None,
    ) -> FavoriteAddResult:
        query_text = self.extract_query_text(raw_text)
        if not query_text:
            return FavoriteAddResult(status="empty")

        _, restaurants = self.store.load_restaurants()
        restaurant = self.match_restaurant(query_text, restaurants)
        if restaurant is None:
            return FavoriteAddResult(status="not_found", query_text=query_text)

        return self.add_restaurant(
            restaurant,
            requested_at=requested_at,
            requested_by_user_id=requested_by_user_id,
            source_text=query_text,
        )

    def add_restaurant(
        self,
        restaurant: Restaurant,
        *,
        requested_at: datetime,
        requested_by_user_id: str | None = None,
        source_text: str | None = None,
    ) -> FavoriteAddResult:
        favorites = self.store.load_favorites()
        if any(item.restaurant_id == restaurant.id for item in favorites):
            return FavoriteAddResult(
                status="already_present",
                restaurant_name=restaurant.name,
                restaurant_id=restaurant.id,
                query_text=source_text,
            )

        favorites.append(
            FavoriteEntry(
                restaurant_id=restaurant.id,
                restaurant_name=restaurant.name,
                added_at=requested_at,
                added_by_user_id=requested_by_user_id,
                source_text=source_text,
            )
        )
        favorites.sort(key=lambda item: (item.restaurant_name.casefold(), item.restaurant_id))
        self.store.save_favorites(favorites)

        return FavoriteAddResult(
            status="added",
            restaurant_name=restaurant.name,
            restaurant_id=restaurant.id,
            query_text=source_text,
        )

    def match_restaurant(self, query_text: str, restaurants: list[Restaurant]) -> Restaurant | None:
        normalized_query = self._normalize_text(query_text)
        if not normalized_query:
            return None

        scored_restaurants: list[tuple[float, Restaurant]] = []
        for restaurant in restaurants:
            score = self._match_score(normalized_query, restaurant.name)
            scored_restaurants.append((score, restaurant))

        if not scored_restaurants:
            return None

        scored_restaurants.sort(key=lambda item: (-item[0], item[1].name.casefold()))
        best_score, best_restaurant = scored_restaurants[0]
        second_score = scored_restaurants[1][0] if len(scored_restaurants) > 1 else 0.0

        threshold = 0.78 if len(normalized_query) >= 6 else 0.9
        if best_score < threshold:
            return None
        if best_score < 0.93 and best_score - second_score < 0.03:
            return None
        return best_restaurant

    def extract_query_text(self, raw_text: str) -> str:
        cleaned = self._clean_mention_text(raw_text)
        cleaned = re.sub(
            r"^(?:please\s+)?(?:add|save|favorite|favourite)\s+",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(
            r"^(?:can|could|would)\s+you\s+(?:please\s+)?(?:add|save)\s+",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"^(?:please\s+)+", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(
            r"\s+(?:to|into)\s+(?:the\s+)?favou?rites?$",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"\s+please$", "", cleaned, flags=re.IGNORECASE)
        return cleaned.strip(" \t\r\n\"'.!,?")

    def _clean_mention_text(self, raw_text: str) -> str:
        cleaned = re.sub(r"<@[^>]+>", " ", raw_text or "")
        return cleaned.strip()

    def _match_score(self, normalized_query: str, restaurant_name: str) -> float:
        normalized_name = self._normalize_text(restaurant_name)
        if not normalized_name:
            return 0.0
        if normalized_query == normalized_name:
            return 1.0
        if normalized_query in normalized_name or normalized_name in normalized_query:
            return 0.96

        query_tokens = set(normalized_query.split())
        name_tokens = set(normalized_name.split())
        if query_tokens and query_tokens.issubset(name_tokens):
            return 0.94

        token_overlap = 0.0
        if query_tokens or name_tokens:
            token_overlap = len(query_tokens & name_tokens) / len(query_tokens | name_tokens)

        similarity = SequenceMatcher(None, normalized_query, normalized_name).ratio()
        return max(similarity, token_overlap)

    def _normalize_text(self, text: str) -> str:
        normalized = text.casefold().replace("&", " and ")
        normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
        return " ".join(normalized.split())
