from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from urllib.parse import quote

from foodbot.catalog_browser import DoorDashBrowserClient
from foodbot.catalog_enrichment import infer_attributes
from foodbot.catalog_models import ParsedStore
from foodbot.catalog_parser import normalize_store_url, parse_store_page
from foodbot.catalog_pipeline import DoorDashCatalogService
from foodbot.catalog_storage import ExportRow
from foodbot.config import AppConfig
from foodbot.geo import haversine_miles
from foodbot.google_maps_ratings import GoogleMapsRatingResolver
from foodbot.models import Restaurant
from foodbot.state_store import StateStore


CAFE_NAME_TERMS = (
    "cafe",
    "coffee",
)
CAFE_CUISINES = {
    "cafe",
    "cafes",
    "coffee",
    "coffee shop",
}
ICE_CREAM_NAME_TERMS = (
    "ice cream",
    "gelato",
    "frozen yogurt",
    "froyo",
    "milkshake",
)
ICE_CREAM_CUISINES = {
    "ice cream",
    "ice cream store",
    "gelato",
    "frozen yogurt",
}
ICE_CREAM_TAGS = {
    "ice cream",
    "ice cream store",
    "gelato",
    "frozen yogurt",
    "milkshake",
    "milkshakes",
}
ICE_CREAM_SUPPORTING_CUISINES = {
    "dessert",
    "desserts",
}
STORE_PATH_PREFIXES = ("/store/", "/en/store/")
MAX_MANUAL_SEARCH_STORE_PAGES = 8


def _slugify(value: str) -> str:
    lowered = value.lower().strip()
    lowered = re.sub(r"[^a-z0-9]+", "-", lowered)
    lowered = re.sub(r"-{2,}", "-", lowered)
    return lowered.strip("-") or "restaurant"


def _stable_restaurant_id(name: str, address: str, doordash_url: str) -> str:
    digest_source = f"{name}|{address}|{doordash_url}"
    digest = hashlib.sha1(digest_source.encode("utf-8")).hexdigest()[:10]
    return f"{_slugify(name)}-{digest}"


def _canonical_name(name: str) -> str:
    text = html.unescape(name).lower().strip()
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    tokens = [token for token in text.split() if token not in {"inc", "llc", "co", "company"}]
    return " ".join(tokens)


def _normalize_text(value: str | None) -> str:
    if not value:
        return ""
    text = html.unescape(value).lower().strip()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _contains_normalized_term(text: str, term: str) -> bool:
    normalized_text = _normalize_text(text)
    normalized_term = _normalize_text(term)
    if not normalized_text or not normalized_term:
        return False
    return f" {normalized_term} " in f" {normalized_text} "


@dataclass(slots=True)
class SuggestedRestaurantAddResult:
    status: str
    restaurant: Restaurant | None = None
    distance_miles: float | None = None
    filter_reason: str | None = None


class RestaurantRefreshService:
    def __init__(self, config: AppConfig, store: StateStore) -> None:
        self.config = config
        self.store = store
        self.catalog = DoorDashCatalogService(config)
        self.google_maps_ratings = GoogleMapsRatingResolver(config, store)
        self.logger = logging.getLogger("foodbot.refresh")

    def refresh(
        self,
        *,
        address: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        radius_miles: float | None = None,
        refreshed_at: datetime | None = None,
        persist_outputs: bool = True,
    ) -> list[Restaurant]:
        self.catalog.run_snapshot(
            address=address,
            latitude=latitude,
            longitude=longitude,
            radius_miles=radius_miles,
        )
        run_input, rows = self.catalog.export_rows(
            address=address,
            latitude=latitude,
            longitude=longitude,
            radius_miles=radius_miles,
        )
        effective_refreshed_at = refreshed_at or datetime.now(self.config.schedule.tzinfo)
        pool_restaurants, _ = self._build_distance_pool(rows, effective_refreshed_at)
        filtered, _ = self._apply_selection_filters(pool_restaurants)
        curated, _ = self._apply_post_generation_filters(filtered)
        rated, _ = self.google_maps_ratings.enrich_and_filter(curated, effective_refreshed_at)
        final = self._apply_manual_overrides(rated)

        pool_restaurants.sort(key=lambda item: (item.straight_line_distance_miles, item.name.lower()))
        final.sort(key=lambda item: (item.straight_line_distance_miles, item.name.lower()))

        if not persist_outputs:
            return final

        self.store.save_restaurant_pool(pool_restaurants, effective_refreshed_at)
        self.store.save_restaurants(final, effective_refreshed_at)
        self.store.export_restaurants_text(
            final,
            effective_refreshed_at,
            archive_copy=self.config.refresh.archive_text_exports,
        )
        return final

    def diagnose_refresh(
        self,
        *,
        address: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        radius_miles: float | None = None,
    ) -> dict:
        latest_run = self.catalog.latest_run(
            address=address,
            latitude=latitude,
            longitude=longitude,
            radius_miles=radius_miles,
        ) or {}
        _, rows = self.catalog.export_rows(
            address=address,
            latitude=latitude,
            longitude=longitude,
            radius_miles=radius_miles,
        )
        refreshed_at = datetime.now(self.config.schedule.tzinfo)
        pool_restaurants, pool_exclusions = self._build_distance_pool(rows, refreshed_at)
        filtered, filter_exclusions = self._apply_selection_filters(pool_restaurants)
        curated, post_generation_exclusions = self._apply_post_generation_filters(filtered)
        rated, google_maps_exclusions = self.google_maps_ratings.enrich_and_filter(curated, refreshed_at)
        final = self._apply_manual_overrides(rated)
        combined_filter_exclusions = filter_exclusions + post_generation_exclusions + google_maps_exclusions

        return {
            "discovery_source": "doordash-browser-catalog",
            "discovered_place_count": int(latest_run.get("restaurants_discovered", 0)),
            "restaurants_parsed": int(latest_run.get("restaurants_parsed", 0)),
            "restaurants_upserted": int(latest_run.get("restaurants_upserted", 0)),
            "pool_exclusions": dict(pool_exclusions),
            "pool_kept_count": len(pool_restaurants),
            "filter_exclusions": dict(combined_filter_exclusions),
            "pre_override_kept_count": len(curated),
            "final_kept_count": len(final),
            "notes": str(latest_run.get("notes") or "").splitlines(),
            "catalog_db": str(self.config.storage.catalog_db),
        }

    def add_suggested_restaurant(
        self,
        query_text: str,
        *,
        refreshed_at: datetime | None = None,
    ) -> SuggestedRestaurantAddResult:
        effective_refreshed_at = refreshed_at or datetime.now(self.config.schedule.tzinfo)
        candidate = self._find_catalog_match(query_text, effective_refreshed_at)
        if candidate is None:
            candidate = self._find_live_doordash_match(query_text, effective_refreshed_at)
        if candidate is None:
            return SuggestedRestaurantAddResult(status="not_found")
        if candidate.straight_line_distance_miles > self.config.location.max_distance_miles:
            return SuggestedRestaurantAddResult(
                status="too_far",
                restaurant=candidate,
                distance_miles=candidate.straight_line_distance_miles,
            )

        evaluated, filter_reason = self._evaluate_manual_candidate(candidate, effective_refreshed_at)
        if evaluated is None:
            return SuggestedRestaurantAddResult(
                status="filtered_out",
                restaurant=candidate,
                distance_miles=candidate.straight_line_distance_miles,
                filter_reason=filter_reason,
            )

        _, current_restaurants = self.store.load_restaurants()
        _, current_pool = self.store.load_restaurant_pool()

        existing_active = self._find_existing_restaurant(evaluated, current_restaurants)
        existing_pool = self._find_existing_restaurant(evaluated, current_pool)
        if existing_active is not None:
            evaluated = self._merge_restaurant(existing_active, evaluated)
        elif existing_pool is not None:
            evaluated = self._merge_restaurant(existing_pool, evaluated)

        updated_restaurants = self._upsert_restaurant(current_restaurants, evaluated)
        updated_pool = self._upsert_restaurant(current_pool, evaluated)
        updated_restaurants.sort(key=lambda item: (item.straight_line_distance_miles, item.name.lower()))
        updated_pool.sort(key=lambda item: (item.straight_line_distance_miles, item.name.lower()))

        self.store.save_restaurant_pool(updated_pool, effective_refreshed_at)
        self.store.save_restaurants(updated_restaurants, effective_refreshed_at)
        self.store.export_restaurants_text(
            updated_restaurants,
            effective_refreshed_at,
            archive_copy=self.config.refresh.archive_text_exports,
        )

        return SuggestedRestaurantAddResult(
            status="already_present" if existing_active is not None else "added",
            restaurant=evaluated,
            distance_miles=evaluated.straight_line_distance_miles,
        )

    def _find_catalog_match(self, query_text: str, refreshed_at: datetime) -> Restaurant | None:
        try:
            _, rows = self.catalog.export_rows(
                address=self.config.location.address,
                latitude=self.config.location.latitude,
                longitude=self.config.location.longitude,
                radius_miles=self.config.location.max_distance_miles,
            )
        except Exception as exc:
            self.logger.warning("Catalog search failed for suggested restaurant %r: %s", query_text, exc)
            return None

        candidates: list[Restaurant] = []
        for row in rows:
            restaurant, _ = self._row_to_restaurant(row, refreshed_at)
            if restaurant is None:
                continue
            candidates.append(restaurant)
        return self._choose_best_query_match(query_text, candidates)

    def _find_live_doordash_match(self, query_text: str, refreshed_at: datetime) -> Restaurant | None:
        try:
            candidates = asyncio.run(self._find_live_doordash_candidates(query_text, refreshed_at))
        except Exception as exc:
            self.logger.warning("Live DoorDash search failed for suggested restaurant %r: %s", query_text, exc)
            return None
        return self._choose_best_query_match(query_text, candidates)

    async def _find_live_doordash_candidates(
        self,
        query_text: str,
        refreshed_at: datetime,
    ) -> list[Restaurant]:
        artifacts_dir = (
            self.config.storage.catalog_artifacts_dir
            / "manual_lookups"
            / refreshed_at.strftime("%Y%m%dT%H%M%S")
        )
        search_urls = self._build_manual_search_urls(query_text)
        discovered_store_urls: list[str] = []
        seen_store_urls: set[str] = set()

        async with DoorDashBrowserClient(
            config=self.config.catalog,
            artifacts_dir=artifacts_dir,
            logger=self.logger,
        ) as browser:
            if self.config.location.address:
                try:
                    await browser.try_set_delivery_address(
                        self.config.location.address,
                        "https://www.doordash.com/restaurants-near-me/",
                    )
                except Exception:  # pragma: no cover - best effort only
                    self.logger.debug("DoorDash address context could not be applied for %r.", query_text)

            for index, url in enumerate(search_urls, start=1):
                snapshot = await browser.fetch_discovery_page(
                    url,
                    artifact_name=f"search_{index:02d}.html",
                )
                if self._is_store_url(snapshot.final_url):
                    normalized_final = normalize_store_url(snapshot.final_url)
                    if normalized_final not in seen_store_urls:
                        seen_store_urls.add(normalized_final)
                        discovered_store_urls.append(normalized_final)
                for store_url in snapshot.store_urls:
                    normalized_store_url = normalize_store_url(store_url)
                    if normalized_store_url in seen_store_urls:
                        continue
                    seen_store_urls.add(normalized_store_url)
                    discovered_store_urls.append(normalized_store_url)
                if len(discovered_store_urls) >= MAX_MANUAL_SEARCH_STORE_PAGES:
                    break

            if not discovered_store_urls:
                return []

            store_snapshots = await browser.fetch_store_pages(
                discovered_store_urls[:MAX_MANUAL_SEARCH_STORE_PAGES],
                concurrency=1,
            )

        candidates: list[Restaurant] = []
        for snapshot in store_snapshots:
            parsed_store = parse_store_page(snapshot.html, snapshot.final_url, snapshot.title)
            restaurant = self._parsed_store_to_restaurant(parsed_store, refreshed_at)
            if restaurant is None:
                continue
            candidates.append(restaurant)
        return candidates

    def _build_manual_search_urls(self, query_text: str) -> list[str]:
        normalized_query = re.sub(r"\s+", " ", query_text.strip())
        if not normalized_query:
            return []
        encoded = quote(normalized_query, safe="")
        return [
            f"https://www.doordash.com/search/store/{encoded}/",
            f"https://www.doordash.com/search/store/{encoded}/?pickup=false",
            f"https://www.doordash.com/consumer/search/?q={encoded}",
        ]

    def _parsed_store_to_restaurant(
        self,
        parsed_store: ParsedStore | None,
        refreshed_at: datetime,
    ) -> Restaurant | None:
        if parsed_store is None:
            return None
        if self.config.filters.require_doordash and not parsed_store.is_active:
            return None
        if parsed_store.latitude is None or parsed_store.longitude is None:
            return None

        distance_miles = haversine_miles(
            self.config.location.latitude,
            self.config.location.longitude,
            parsed_store.latitude,
            parsed_store.longitude,
        )
        attributes = infer_attributes(parsed_store)
        evidence_summary = _summarize_vegetarian_evidence(attributes.vegetarian.evidence)
        has_vegetarian_option = (
            attributes.vegetarian.score is not None
            and attributes.vegetarian.score >= self.config.filters.minimum_vegetarian_score
        )
        store_url = normalize_store_url(parsed_store.canonical_store_url or parsed_store.store_url)

        return Restaurant(
            id=_stable_restaurant_id(parsed_store.name, parsed_store.address, store_url),
            name=parsed_store.name,
            address=parsed_store.address,
            latitude=float(parsed_store.latitude),
            longitude=float(parsed_store.longitude),
            straight_line_distance_miles=round(distance_miles, 3),
            doordash_url=store_url,
            doordash_store_id=parsed_store.platform_store_id,
            has_vegetarian_option=has_vegetarian_option,
            vegetarian_evidence=evidence_summary,
            vegetarian_score=attributes.vegetarian.score,
            vegetarian_label=attributes.vegetarian.label,
            cuisine=attributes.cuisine,
            price_tier=attributes.price_tier,
            tags=list(attributes.secondary_cuisines),
            last_verified_at=refreshed_at,
            source="doordash_manual_search",
        )

    def _evaluate_manual_candidate(
        self,
        restaurant: Restaurant,
        refreshed_at: datetime,
    ) -> tuple[Restaurant | None, str | None]:
        filtered, filter_exclusions = self._apply_selection_filters([restaurant])
        if not filtered:
            return None, next(iter(filter_exclusions), "selection_filter")

        curated, post_generation_exclusions = self._apply_post_generation_filters(filtered)
        if not curated:
            return None, next(iter(post_generation_exclusions), "post_generation_filter")

        rated, google_maps_exclusions = self.google_maps_ratings.enrich_and_filter(curated, refreshed_at)
        if not rated:
            return None, next(iter(google_maps_exclusions), "google_maps_filter")

        adjusted = self._apply_manual_override_to_restaurant(rated[0])
        if adjusted is None:
            return None, "manual_override_excluded"
        return adjusted, None

    def _apply_manual_override_to_restaurant(self, restaurant: Restaurant) -> Restaurant | None:
        payload = self.store.load_manual_overrides()
        exclude_ids = set(payload.get("exclude_ids", []))
        if restaurant.id in exclude_ids:
            return None

        override_data = payload.get("overrides", {}).get(restaurant.id, {})
        if override_data.get("excluded"):
            return None

        adjusted = restaurant.to_dict()
        adjusted.update({key: value for key, value in override_data.items() if key != "excluded"})
        return Restaurant.from_dict(adjusted)

    def _find_existing_restaurant(
        self,
        candidate: Restaurant,
        restaurants: list[Restaurant],
    ) -> Restaurant | None:
        for restaurant in restaurants:
            if self._same_restaurant_identity(restaurant, candidate):
                return restaurant
        return None

    def _same_restaurant_identity(self, left: Restaurant, right: Restaurant) -> bool:
        if left.doordash_store_id and right.doordash_store_id:
            return left.doordash_store_id == right.doordash_store_id
        if left.doordash_url and right.doordash_url:
            return normalize_store_url(left.doordash_url) == normalize_store_url(right.doordash_url)
        return (
            left.name.strip().casefold() == right.name.strip().casefold()
            and left.address.strip().casefold() == right.address.strip().casefold()
        )

    def _merge_restaurant(self, existing: Restaurant, candidate: Restaurant) -> Restaurant:
        merged = existing.to_dict()
        for key, value in candidate.to_dict().items():
            if key == "id":
                continue
            if value is None:
                continue
            if isinstance(value, str) and not value:
                continue
            if isinstance(value, list) and not value:
                continue
            merged[key] = value
        return Restaurant.from_dict(merged)

    def _upsert_restaurant(self, restaurants: list[Restaurant], candidate: Restaurant) -> list[Restaurant]:
        updated: list[Restaurant] = []
        replaced = False
        for restaurant in restaurants:
            if self._same_restaurant_identity(restaurant, candidate):
                updated.append(candidate)
                replaced = True
                continue
            updated.append(restaurant)
        if not replaced:
            updated.append(candidate)
        return updated

    def _choose_best_query_match(
        self,
        query_text: str,
        restaurants: list[Restaurant],
    ) -> Restaurant | None:
        normalized_query = _normalize_text(query_text)
        if not normalized_query:
            return None

        scored_restaurants: list[tuple[float, Restaurant]] = []
        for restaurant in restaurants:
            score = self._match_score(normalized_query, restaurant.name)
            scored_restaurants.append((score, restaurant))

        if not scored_restaurants:
            return None

        scored_restaurants.sort(
            key=lambda item: (-item[0], item[1].straight_line_distance_miles, item[1].name.casefold())
        )
        best_score, best_restaurant = scored_restaurants[0]
        second_score = scored_restaurants[1][0] if len(scored_restaurants) > 1 else 0.0

        threshold = 0.78 if len(normalized_query) >= 6 else 0.9
        if best_score < threshold:
            return None
        if best_score < 0.93 and best_score - second_score < 0.03:
            return None
        return best_restaurant

    def _match_score(self, normalized_query: str, restaurant_name: str) -> float:
        normalized_name = _normalize_text(restaurant_name)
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

    def _is_store_url(self, url: str) -> bool:
        normalized_url = normalize_store_url(url)
        return normalized_url.startswith("https://www.doordash.com/store/") or normalized_url.startswith(
            "https://www.doordash.com/en/store/"
        )

    def _build_distance_pool(
        self,
        rows: list[ExportRow],
        refreshed_at: datetime,
    ) -> tuple[list[Restaurant], Counter[str]]:
        exclusions: Counter[str] = Counter()
        restaurants: list[Restaurant] = []

        for row in rows:
            restaurant, reason = self._row_to_restaurant(row, refreshed_at)
            if restaurant is None:
                exclusions[reason] += 1
                continue
            restaurants.append(restaurant)

        deduped: dict[str, Restaurant] = {}
        for restaurant in restaurants:
            deduped[restaurant.id] = restaurant
        return list(deduped.values()), exclusions

    def _row_to_restaurant(
        self,
        row: ExportRow,
        refreshed_at: datetime,
    ) -> tuple[Restaurant | None, str]:
        if self.config.filters.require_doordash and not row.is_active:
            return None, "inactive_on_doordash"
        if row.lat is None or row.lon is None:
            return None, "missing_coordinates"
        if row.distance_miles is None:
            return None, "missing_distance"

        evidence_payload = _load_json(row.vegetarian_evidence_json, {})
        evidence_summary = _summarize_vegetarian_evidence(evidence_payload)
        has_vegetarian_option = (
            row.vegetarian_score is not None
            and row.vegetarian_score >= self.config.filters.minimum_vegetarian_score
        )

        restaurant = Restaurant(
            id=_stable_restaurant_id(row.canonical_name, row.address, row.store_url),
            name=row.canonical_name,
            address=row.address,
            latitude=float(row.lat),
            longitude=float(row.lon),
            straight_line_distance_miles=float(row.distance_miles),
            doordash_url=row.store_url,
            doordash_store_id=row.platform_store_id,
            has_vegetarian_option=has_vegetarian_option,
            vegetarian_evidence=evidence_summary,
            vegetarian_score=row.vegetarian_score,
            vegetarian_label=row.vegetarian_label,
            cuisine=row.cuisine,
            price_tier=row.price_tier,
            tags=_load_json(row.secondary_cuisines_json, []),
            last_verified_at=refreshed_at,
            source="doordash_catalog",
        )
        return restaurant, "included"

    def _apply_selection_filters(self, restaurants: list[Restaurant]) -> tuple[list[Restaurant], Counter[str]]:
        excluded_cuisines = {cuisine.lower() for cuisine in self.config.filters.excluded_cuisines}
        excluded_chains = {name.lower() for name in self.config.filters.excluded_chains}
        exclusions: Counter[str] = Counter()
        filtered: list[Restaurant] = []

        for restaurant in restaurants:
            if self.config.filters.require_vegetarian:
                if restaurant.vegetarian_score is None:
                    exclusions["missing_vegetarian_score"] += 1
                    continue
                if restaurant.vegetarian_score < self.config.filters.minimum_vegetarian_score:
                    exclusions["vegetarian_score_too_low"] += 1
                    continue
            if self.config.filters.max_price_tier is not None and restaurant.price_tier is not None:
                if restaurant.price_tier > self.config.filters.max_price_tier:
                    exclusions["price_tier_too_high"] += 1
                    continue
            if restaurant.cuisine and restaurant.cuisine.lower() in excluded_cuisines:
                exclusions["excluded_cuisine"] += 1
                continue
            if restaurant.name.lower() in excluded_chains:
                exclusions["excluded_chain"] += 1
                continue
            filtered.append(restaurant)

        deduped = self._dedupe_obvious_restaurants(filtered, exclusions)
        return deduped, exclusions

    def _apply_post_generation_filters(
        self,
        restaurants: list[Restaurant],
    ) -> tuple[list[Restaurant], Counter[str]]:
        exclusions: Counter[str] = Counter()
        if not restaurants:
            return [], exclusions

        shared_address_counts = Counter(
            _normalize_text(restaurant.address)
            for restaurant in restaurants
            if _normalize_text(restaurant.address)
        )
        filtered: list[Restaurant] = []

        for restaurant in restaurants:
            if self.config.filters.exclude_cafes and self._is_cafe_like(restaurant):
                exclusions["excluded_cafe_like"] += 1
                continue
            if self.config.filters.exclude_ice_cream_shops and self._is_ice_cream_shop(restaurant):
                exclusions["excluded_ice_cream_shop"] += 1
                continue
            if (
                self.config.filters.exclude_ghost_kitchens
                and self._is_probable_ghost_kitchen(restaurant, shared_address_counts)
            ):
                exclusions["excluded_ghost_kitchen"] += 1
                continue
            filtered.append(restaurant)

        return filtered, exclusions

    def _is_cafe_like(self, restaurant: Restaurant) -> bool:
        name = _normalize_text(restaurant.name)
        cuisine = _normalize_text(restaurant.cuisine)
        if any(_contains_normalized_term(name, term) for term in CAFE_NAME_TERMS):
            return True
        return cuisine in CAFE_CUISINES

    def _is_ice_cream_shop(self, restaurant: Restaurant) -> bool:
        name = _normalize_text(restaurant.name)
        cuisine = _normalize_text(restaurant.cuisine)
        tags = {_normalize_text(tag) for tag in restaurant.tags}

        if any(_contains_normalized_term(name, term) for term in ICE_CREAM_NAME_TERMS):
            return True
        if cuisine in ICE_CREAM_CUISINES:
            return True
        if "ice cream store" in tags:
            return True
        return cuisine in ICE_CREAM_SUPPORTING_CUISINES and bool(tags & ICE_CREAM_TAGS)

    def _is_probable_ghost_kitchen(
        self,
        restaurant: Restaurant,
        shared_address_counts: Counter[str],
    ) -> bool:
        name = _normalize_text(restaurant.name)
        if any(_contains_normalized_term(name, term) for term in self.config.filters.ghost_kitchen_name_terms):
            return True

        address_key = _normalize_text(restaurant.address)
        if not address_key:
            return False

        # Multiple unrelated brands sharing the same exact address is a strong virtual-brand signal.
        return (
            shared_address_counts[address_key]
            >= self.config.filters.ghost_kitchen_shared_address_threshold
        )

    def _dedupe_obvious_restaurants(
        self,
        restaurants: list[Restaurant],
        exclusions: Counter[str],
    ) -> list[Restaurant]:
        deduped: list[Restaurant] = []
        first_by_name: dict[str, Restaurant] = {}
        for restaurant in sorted(restaurants, key=lambda item: item.straight_line_distance_miles):
            canonical = _canonical_name(restaurant.name)
            existing = first_by_name.get(canonical)
            if existing is None:
                first_by_name[canonical] = restaurant
                deduped.append(restaurant)
                continue
            if abs(existing.straight_line_distance_miles - restaurant.straight_line_distance_miles) <= 1.0:
                exclusions["duplicate_name_nearby"] += 1
                continue
            deduped.append(restaurant)
        return deduped

    def _apply_manual_overrides(self, restaurants: list[Restaurant]) -> list[Restaurant]:
        payload = self.store.load_manual_overrides()
        exclude_ids = set(payload.get("exclude_ids", []))
        overrides = payload.get("overrides", {})

        merged: dict[str, Restaurant] = {}
        for restaurant in restaurants:
            if restaurant.id in exclude_ids:
                continue

            override_data = overrides.get(restaurant.id, {})
            if override_data.get("excluded"):
                continue

            adjusted = restaurant.to_dict()
            adjusted.update({key: value for key, value in override_data.items() if key != "excluded"})
            merged[restaurant.id] = Restaurant.from_dict(adjusted)

        for payload_item in payload.get("include", []):
            included = Restaurant.from_dict(payload_item)
            if included.id in exclude_ids:
                continue
            merged[included.id] = included

        return list(merged.values())


def _load_json(raw_value: str, default):
    try:
        return json.loads(raw_value)
    except (TypeError, ValueError):
        return default


def _summarize_vegetarian_evidence(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    parts: list[str] = []
    section_hits = payload.get("section_hits") or []
    explicit_hits = payload.get("explicit_hits") or []
    main_hits = payload.get("main_hits") or []
    if section_hits:
        parts.append(f"sections: {', '.join(section_hits[:3])}")
    if explicit_hits:
        parts.append(f"explicit items: {', '.join(explicit_hits[:3])}")
    if main_hits:
        parts.append(f"mains: {', '.join(main_hits[:3])}")
    return " | ".join(parts)
