from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import quote_plus

from playwright.async_api import BrowserContext, Page, async_playwright

from foodbot.catalog_browser import USER_AGENT, _resolve_browser_path
from foodbot.config import AppConfig
from foodbot.models import Restaurant, parse_datetime, serialize_datetime
from foodbot.state_store import StateStore


GOOGLE_MAPS_SEARCH_URL = "https://www.google.com/maps/search/?api=1&query={query}"
GOOGLE_MAPS_RATING_CACHE_KEY = "google_maps_ratings"
STAR_LABEL_PATTERN = re.compile(r"(?P<rating>[0-5](?:\.\d)?)\s+stars?\b", re.IGNORECASE)
REVIEW_COUNT_PATTERN = re.compile(r"\b(?P<count>\d[\d,]*)\s+reviews?\b", re.IGNORECASE)
FLOAT_LINE_PATTERN = re.compile(r"^[0-5](?:\.\d)?$")


@dataclass(slots=True)
class GoogleMapsLookupResult:
    status: str
    checked_at: datetime
    rating: float | None = None
    review_count: int | None = None
    google_maps_url: str | None = None
    last_error: str | None = None

    @classmethod
    def from_cache_dict(cls, payload: dict) -> "GoogleMapsLookupResult":
        checked_at = parse_datetime(payload.get("checked_at"))
        if checked_at is None:
            raise ValueError("checked_at is required for cached Google Maps rating entries.")
        return cls(
            status=str(payload.get("status", "unknown")),
            checked_at=checked_at,
            rating=float(payload["rating"]) if payload.get("rating") is not None else None,
            review_count=int(payload["review_count"]) if payload.get("review_count") is not None else None,
            google_maps_url=payload.get("google_maps_url"),
            last_error=payload.get("last_error"),
        )

    def to_cache_dict(self) -> dict:
        return {
            "status": self.status,
            "checked_at": serialize_datetime(self.checked_at),
            "rating": self.rating,
            "review_count": self.review_count,
            "google_maps_url": self.google_maps_url,
            "last_error": self.last_error,
        }


class GoogleMapsRatingResolver:
    def __init__(self, config: AppConfig, store: StateStore) -> None:
        self.config = config
        self.store = store
        self.logger = logging.getLogger("foodbot.google_maps")

    def enrich_and_filter(self, restaurants: list[Restaurant], checked_at: datetime) -> tuple[list[Restaurant], Counter[str]]:
        if not restaurants:
            return [], Counter()

        cache_payload = self.store.load_resolver_cache()
        rating_cache = cache_payload.setdefault(GOOGLE_MAPS_RATING_CACHE_KEY, {})
        updated_cache = False

        cached_results: dict[str, GoogleMapsLookupResult] = {}
        stale_restaurants: list[Restaurant] = []
        for restaurant in restaurants:
            raw_entry = rating_cache.get(restaurant.id)
            if not isinstance(raw_entry, dict):
                stale_restaurants.append(restaurant)
                continue
            try:
                cached = GoogleMapsLookupResult.from_cache_dict(raw_entry)
            except ValueError:
                stale_restaurants.append(restaurant)
                continue
            cached_results[restaurant.id] = cached
            if self._is_stale(cached, checked_at):
                stale_restaurants.append(restaurant)

        budget = self._lookup_budget()
        to_lookup = stale_restaurants
        if budget is not None:
            to_lookup = stale_restaurants[:budget]

        if to_lookup:
            fresh_results = asyncio.run(self._lookup_many(to_lookup, checked_at))
            for restaurant_id, result in fresh_results.items():
                cached_results[restaurant_id] = result
                rating_cache[restaurant_id] = result.to_cache_dict()
            if fresh_results:
                updated_cache = True

        if updated_cache:
            cache_payload["updated_at"] = serialize_datetime(checked_at)
            self.store.save_resolver_cache(cache_payload)

        exclusions: Counter[str] = Counter()
        filtered: list[Restaurant] = []
        minimum_rating = self.config.filters.minimum_google_maps_rating

        for restaurant in restaurants:
            enriched = self._apply_cached_result(restaurant, cached_results.get(restaurant.id))
            if (
                minimum_rating is not None
                and enriched.google_maps_rating is not None
                and enriched.google_maps_rating < minimum_rating
            ):
                exclusions["google_maps_rating_too_low"] += 1
                continue
            filtered.append(enriched)

        return filtered, exclusions

    def _apply_cached_result(
        self,
        restaurant: Restaurant,
        cached_result: GoogleMapsLookupResult | None,
    ) -> Restaurant:
        if cached_result is None:
            return restaurant
        payload = restaurant.to_dict()
        payload["google_maps_rating"] = cached_result.rating
        payload["google_maps_review_count"] = cached_result.review_count
        payload["google_maps_url"] = cached_result.google_maps_url
        payload["google_maps_checked_at"] = serialize_datetime(cached_result.checked_at)
        return Restaurant.from_dict(payload)

    def _is_stale(self, cached_result: GoogleMapsLookupResult, checked_at: datetime) -> bool:
        recheck_days = int(self.config.refresh.recheck_days)
        if recheck_days <= 0:
            return True
        return cached_result.checked_at + timedelta(days=recheck_days) <= checked_at

    def _lookup_budget(self) -> int | None:
        max_lookups = int(self.config.refresh.max_lookups_per_run)
        if max_lookups <= 0:
            return None
        return max_lookups

    async def _lookup_many(
        self,
        restaurants: list[Restaurant],
        checked_at: datetime,
    ) -> dict[str, GoogleMapsLookupResult]:
        executable_path = _resolve_browser_path(self.config.catalog.browser_executable_path)
        if not executable_path:
            self.logger.warning("Skipping Google Maps ratings: no Chromium executable was found.")
            return {}

        results: dict[str, GoogleMapsLookupResult] = {}
        last_request_started = 0.0
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                headless=self.config.catalog.headless,
                executable_path=executable_path,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = await browser.new_context(
                user_agent=USER_AGENT,
                locale="en-US",
                viewport={"width": 1400, "height": 2200},
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            try:
                for restaurant in restaurants:
                    delay = random.uniform(self.config.catalog.min_delay_seconds, self.config.catalog.max_delay_seconds)
                    now = time.monotonic()
                    wait_seconds = max(0.0, (last_request_started + delay) - now)
                    if wait_seconds > 0:
                        await asyncio.sleep(wait_seconds)
                    last_request_started = time.monotonic()
                    results[restaurant.id] = await self._lookup_one(context, restaurant, checked_at)
            finally:
                await context.close()
                await browser.close()
        return results

    async def _lookup_one(
        self,
        context: BrowserContext,
        restaurant: Restaurant,
        checked_at: datetime,
    ) -> GoogleMapsLookupResult:
        page = await context.new_page()
        query = quote_plus(f"{restaurant.name} {restaurant.address}")
        url = GOOGLE_MAPS_SEARCH_URL.format(query=query)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=self.config.catalog.page_timeout_ms)
            await page.wait_for_timeout(max(4000, self.config.catalog.settle_timeout_ms))
            body_text = await self._safe_body_text(page)
            aria_labels = await self._extract_relevant_aria_labels(page)
            if not self._is_confident_match(restaurant, page.url, body_text):
                return GoogleMapsLookupResult(
                    status="not_found",
                    checked_at=checked_at,
                    google_maps_url=page.url,
                )

            rating = self._extract_rating(body_text, aria_labels)
            review_count = self._extract_review_count(body_text, aria_labels)
            status = "matched" if rating is not None else "no_rating"
            return GoogleMapsLookupResult(
                status=status,
                checked_at=checked_at,
                rating=rating,
                review_count=review_count,
                google_maps_url=page.url,
            )
        except Exception as exc:  # pragma: no cover - exercised in integration only
            self.logger.warning("Google Maps rating lookup failed for %s: %s", restaurant.name, exc)
            return GoogleMapsLookupResult(
                status="error",
                checked_at=checked_at,
                last_error=str(exc),
            )
        finally:
            await page.close()

    async def _safe_body_text(self, page: Page) -> str:
        try:
            return await page.locator("body").inner_text(timeout=5000)
        except Exception:
            return ""

    async def _extract_relevant_aria_labels(self, page: Page) -> list[str]:
        try:
            values = await page.locator(
                '[aria-label*="star" i], [aria-label*="review" i], [aria-label*="rating" i]'
            ).evaluate_all(
                """
                (els) => els
                  .map((el) => (el.getAttribute('aria-label') || '').trim())
                  .filter(Boolean)
                """
            )
        except Exception:
            return []
        return [value for value in values if value]

    def _is_confident_match(self, restaurant: Restaurant, final_url: str, body_text: str) -> bool:
        if "/maps/place/" not in final_url and "/maps/place/" not in final_url.replace("%20", " "):
            return False

        normalized_body = _normalize_google_text(body_text)
        if not normalized_body:
            return False

        normalized_name = _normalize_google_text(restaurant.name)
        if normalized_name not in normalized_body:
            return False

        street_number = _extract_street_number(restaurant.address)
        if street_number and street_number not in normalized_body.split():
            return False

        address_tokens = _important_address_tokens(restaurant.address)
        if address_tokens:
            matched_tokens = sum(1 for token in address_tokens if token in normalized_body.split())
            if matched_tokens < min(2, len(address_tokens)):
                return False

        return True

    def _extract_rating(self, body_text: str, aria_labels: list[str]) -> float | None:
        for label in aria_labels:
            match = STAR_LABEL_PATTERN.search(label)
            if not match:
                continue
            rating = float(match.group("rating"))
            if 0.0 <= rating <= 5.0:
                return rating

        top_lines = [line.strip() for line in body_text.splitlines() if line.strip()]
        for index, line in enumerate(top_lines[:25]):
            if FLOAT_LINE_PATTERN.match(line):
                rating = float(line)
                if 0.0 <= rating <= 5.0:
                    if index + 1 < len(top_lines) and "restaurant" in top_lines[index + 1].lower():
                        return rating
                    return rating
        return None

    def _extract_review_count(self, body_text: str, aria_labels: list[str]) -> int | None:
        for label in aria_labels:
            match = REVIEW_COUNT_PATTERN.search(label)
            if match:
                return int(match.group("count").replace(",", ""))
        match = REVIEW_COUNT_PATTERN.search(body_text)
        if match:
            return int(match.group("count").replace(",", ""))
        return None


def _normalize_google_text(value: str) -> str:
    lowered = value.casefold().replace("&", " and ")
    lowered = re.sub(r"[^a-z0-9]+", " ", lowered)
    return " ".join(lowered.split())


def _extract_street_number(address: str) -> str | None:
    match = re.match(r"\s*(\d+)\b", address or "")
    if not match:
        return None
    return match.group(1)


def _important_address_tokens(address: str) -> list[str]:
    normalized = _normalize_google_text(address)
    tokens = [
        token
        for token in normalized.split()
        if token not in {"berkeley", "california", "ca", "united", "states", "usa", "avenue", "street", "road"}
    ]
    return tokens[:4]
