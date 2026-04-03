from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from urllib.parse import urlparse

import requests

from foodbot.catalog_browser import DoorDashBrowserClient
from foodbot.catalog_enrichment import infer_attributes
from foodbot.catalog_models import CatalogRunInput, CatalogRunSummary
from foodbot.catalog_parser import extract_platform_store_id, normalize_store_url, parse_store_page
from foodbot.catalog_storage import CatalogStore, ExportRow
from foodbot.config import AppConfig
from foodbot.geo import haversine_miles


NOMINATIM_HEADERS = {"User-Agent": "FoodBot/1.0 (batch catalog builder)"}
STORE_PATH_PREFIXES = ("/store/", "/en/store/")
STATE_ABBREVIATIONS = {
    "alabama": "al",
    "alaska": "ak",
    "arizona": "az",
    "arkansas": "ar",
    "california": "ca",
    "colorado": "co",
    "connecticut": "ct",
    "delaware": "de",
    "district of columbia": "dc",
    "florida": "fl",
    "georgia": "ga",
    "hawaii": "hi",
    "idaho": "id",
    "illinois": "il",
    "indiana": "in",
    "iowa": "ia",
    "kansas": "ks",
    "kentucky": "ky",
    "louisiana": "la",
    "maine": "me",
    "maryland": "md",
    "massachusetts": "ma",
    "michigan": "mi",
    "minnesota": "mn",
    "mississippi": "ms",
    "missouri": "mo",
    "montana": "mt",
    "nebraska": "ne",
    "nevada": "nv",
    "new hampshire": "nh",
    "new jersey": "nj",
    "new mexico": "nm",
    "new york": "ny",
    "north carolina": "nc",
    "north dakota": "nd",
    "ohio": "oh",
    "oklahoma": "ok",
    "oregon": "or",
    "pennsylvania": "pa",
    "rhode island": "ri",
    "south carolina": "sc",
    "south dakota": "sd",
    "tennessee": "tn",
    "texas": "tx",
    "utah": "ut",
    "vermont": "vt",
    "virginia": "va",
    "washington": "wa",
    "west virginia": "wv",
    "wisconsin": "wi",
    "wyoming": "wy",
}


class DoorDashCatalogService:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.store = CatalogStore(config.storage.catalog_db)
        self.logger = logging.getLogger("foodbot.catalog")

    def run_snapshot(
        self,
        *,
        address: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        radius_miles: float | None = None,
    ) -> CatalogRunSummary:
        run_input = self.resolve_run_input(
            address=address,
            latitude=latitude,
            longitude=longitude,
            radius_miles=radius_miles,
        )
        self.store.initialize()
        run_id = self.store.start_run(run_input)

        summary: CatalogRunSummary | None = None
        try:
            summary = asyncio.run(self._run_async(run_id, run_input))
            self.store.finish_run(
                run_id=run_id,
                restaurants_discovered=summary.restaurants_discovered,
                restaurants_parsed=summary.restaurants_parsed,
                restaurants_upserted=summary.restaurants_upserted,
                notes=summary.notes,
            )
            return summary
        except Exception as exc:
            notes = [f"Run failed: {exc}"]
            if summary is not None:
                notes = summary.notes + notes
            self.store.finish_run(
                run_id=run_id,
                restaurants_discovered=summary.restaurants_discovered if summary else 0,
                restaurants_parsed=summary.restaurants_parsed if summary else 0,
                restaurants_upserted=summary.restaurants_upserted if summary else 0,
                notes=notes,
            )
            raise

    def export_rows(
        self,
        *,
        address: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        radius_miles: float | None = None,
    ) -> tuple[CatalogRunInput, list[ExportRow]]:
        run_input = self.resolve_run_input(
            address=address,
            latitude=latitude,
            longitude=longitude,
            radius_miles=radius_miles,
        )
        self.store.initialize()
        return run_input, self.store.export_rows(run_input.delivery_location_context)

    def latest_run(
        self,
        *,
        address: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        radius_miles: float | None = None,
    ) -> dict | None:
        run_input = self.resolve_run_input(
            address=address,
            latitude=latitude,
            longitude=longitude,
            radius_miles=radius_miles,
        )
        self.store.initialize()
        return self.store.latest_run(run_input)

    def resolve_run_input(
        self,
        *,
        address: str | None,
        latitude: float | None,
        longitude: float | None,
        radius_miles: float | None,
    ) -> CatalogRunInput:
        resolved_address = (address or self.config.location.address or "").strip() or None
        resolved_latitude = latitude if latitude is not None else self.config.location.latitude
        resolved_longitude = longitude if longitude is not None else self.config.location.longitude
        resolved_radius = radius_miles if radius_miles is not None else self.config.location.max_distance_miles
        delivery_location_context = build_delivery_location_context(
            address=resolved_address,
            latitude=resolved_latitude,
            longitude=resolved_longitude,
            radius_miles=resolved_radius,
        )
        return CatalogRunInput(
            address=resolved_address,
            latitude=resolved_latitude,
            longitude=resolved_longitude,
            radius_miles=resolved_radius,
            delivery_location_context=delivery_location_context,
        )

    async def _run_async(self, run_id: int, run_input: CatalogRunInput) -> CatalogRunSummary:
        self.logger.info("Starting DoorDash catalog snapshot for %s", run_input.delivery_location_context)
        notes = [f"Delivery context: {run_input.delivery_location_context}"]
        seed_urls = self._build_seed_urls(run_input)
        notes.append(f"Seed discovery pages: {len(seed_urls)}")

        discovery_page_count = 0
        parse_failures = 0
        missing_coordinate_count = 0
        out_of_radius_count = 0
        upserted_count = 0
        parsed_count = 0
        fetched_store_page_count = 0
        additional_store_urls_from_store_pages = 0
        discovered_store_urls: list[str] = []
        seen_store_keys: set[str] = set()
        fetched_store_urls: set[str] = set()
        seen_discovery_urls: set[str] = set()
        queued_discovery_urls: deque[str] = deque(seed_urls)
        queued_store_urls: deque[str] = deque()

        async with DoorDashBrowserClient(
            config=self.config.catalog,
            artifacts_dir=self.config.storage.catalog_artifacts_dir / f"run_{run_id}",
            logger=self.logger,
        ) as browser:
            address_context_applied = False
            if run_input.address and self.config.catalog.attempt_exact_address_context and seed_urls:
                address_context_applied = await browser.try_set_delivery_address(run_input.address, seed_urls[0])
                if not address_context_applied:
                    notes.append(
                        "Exact delivery address could not be applied before discovery; proceeding with fallback discovery."
                    )
            while queued_discovery_urls and discovery_page_count < self.config.catalog.max_discovery_pages:
                url = queued_discovery_urls.popleft()
                normalized_url = _normalize_discovery_url(url)
                if normalized_url in seen_discovery_urls:
                    continue
                seen_discovery_urls.add(normalized_url)
                discovery_page_count += 1
                self.logger.info(
                    "Fetching discovery page %s/%s: %s",
                    discovery_page_count,
                    self.config.catalog.max_discovery_pages,
                    normalized_url,
                )
                try:
                    snapshot = await browser.fetch_discovery_page(
                        normalized_url,
                        artifact_name=f"discovery/{discovery_page_count:03d}.html",
                    )
                except Exception as exc:
                    self.logger.warning("Discovery page fetch failed for %s: %s", normalized_url, exc)
                    notes.append(f"Discovery page fetch failed: {normalized_url} ({exc})")
                    continue
                self.logger.info(
                    "Discovery page %s yielded %s store URLs and %s follow-up URLs.",
                    discovery_page_count,
                    len(snapshot.store_urls),
                    len(snapshot.discovery_urls),
                )
                direct_store_url = normalize_store_url(snapshot.final_url)
                if urlparse(direct_store_url).path.startswith(STORE_PATH_PREFIXES):
                    _enqueue_store_url(
                        direct_store_url,
                        seen_store_keys=seen_store_keys,
                        discovered_store_urls=discovered_store_urls,
                        queued_store_urls=queued_store_urls,
                    )
                for store_url in snapshot.store_urls:
                    _enqueue_store_url(
                        store_url,
                        seen_store_keys=seen_store_keys,
                        discovered_store_urls=discovered_store_urls,
                        queued_store_urls=queued_store_urls,
                    )
                for discovery_url in snapshot.discovery_urls:
                    normalized_child = _normalize_discovery_url(discovery_url)
                    if normalized_child in seen_discovery_urls:
                        continue
                    if not _is_allowed_discovery_url(normalized_child):
                        continue
                    queued_discovery_urls.append(normalized_child)

            if (
                run_input.address
                and self.config.catalog.attempt_exact_address_context
                and discovered_store_urls
                and not address_context_applied
            ):
                success = await browser.try_set_delivery_address(run_input.address, discovered_store_urls[0])
                if not success:
                    notes.append(
                        "Exact delivery address could not be applied in the browser session; using anonymous SEO pages."
                    )
            notes.append(f"Discovery pages crawled: {discovery_page_count}")
            self.logger.info("Queued %s unique store URLs from discovery pages.", len(discovered_store_urls))

            batch_size = max(10, self.config.catalog.concurrent_store_pages * 4)
            while queued_store_urls:
                remaining_budget = None
                if self.config.catalog.max_store_pages is not None:
                    remaining_budget = self.config.catalog.max_store_pages - len(fetched_store_urls)
                    if remaining_budget <= 0:
                        break

                batch_urls: list[str] = []
                while queued_store_urls and (remaining_budget is None or len(batch_urls) < remaining_budget):
                    candidate_url = queued_store_urls.popleft()
                    if candidate_url in fetched_store_urls:
                        continue
                    fetched_store_urls.add(candidate_url)
                    batch_urls.append(candidate_url)
                    if len(batch_urls) >= batch_size:
                        break

                if not batch_urls:
                    continue

                self.logger.info(
                    "Fetching store batch of %s pages (%s unique stores discovered so far).",
                    len(batch_urls),
                    len(discovered_store_urls),
                )
                snapshots = await browser.fetch_store_pages(
                    batch_urls,
                    concurrency=self.config.catalog.concurrent_store_pages,
                )
                fetched_store_page_count += len(snapshots)

                for snapshot in snapshots:
                    new_link_count = 0
                    for store_url in snapshot.store_urls:
                        if _enqueue_store_url(
                            store_url,
                            seen_store_keys=seen_store_keys,
                            discovered_store_urls=discovered_store_urls,
                            queued_store_urls=queued_store_urls,
                        ):
                            new_link_count += 1
                    additional_store_urls_from_store_pages += new_link_count

                    parsed_store = parse_store_page(snapshot.html, snapshot.final_url, snapshot.title)
                    if parsed_store is None or not parsed_store.name:
                        parse_failures += 1
                        continue
                    parsed_count += 1
                    if parsed_store.latitude is None or parsed_store.longitude is None:
                        missing_coordinate_count += 1
                        continue
                    distance_miles = haversine_miles(
                        run_input.latitude,
                        run_input.longitude,
                        parsed_store.latitude,
                        parsed_store.longitude,
                    )
                    if distance_miles > run_input.radius_miles:
                        out_of_radius_count += 1
                        continue
                    attributes = infer_attributes(parsed_store)
                    self.store.upsert_store(
                        dedupe_key=_restaurant_dedupe_key(parsed_store),
                        parsed_store=parsed_store,
                        attributes=attributes,
                        delivery_location_context=run_input.delivery_location_context,
                        distance_miles=round(distance_miles, 3),
                    )
                    upserted_count += 1

            notes.append(f"Unique store URLs discovered: {len(discovered_store_urls)}")
            notes.append(f"Store pages fetched successfully: {fetched_store_page_count}")
            if additional_store_urls_from_store_pages:
                notes.append(
                    "Additional store URLs discovered from store pages: "
                    f"{additional_store_urls_from_store_pages}"
                )
            if self.config.catalog.max_store_pages is not None and queued_store_urls:
                notes.append(
                    "Store page fetch cap reached before visiting all discovered store URLs: "
                    f"{len(queued_store_urls)} still queued."
                )
            notes.extend(browser.notes)

        if parse_failures:
            notes.append(f"Store pages skipped due to parse failures: {parse_failures}")
        if missing_coordinate_count:
            notes.append(f"Store pages skipped due to missing coordinates: {missing_coordinate_count}")
        if out_of_radius_count:
            notes.append(f"Discovered stores beyond radius: {out_of_radius_count}")

        self.logger.info(
            "DoorDash catalog snapshot finished: discovered=%s parsed=%s upserted=%s",
            len(discovered_store_urls),
            parsed_count,
            upserted_count,
        )
        return CatalogRunSummary(
            run_id=run_id,
            restaurants_discovered=len(discovered_store_urls),
            restaurants_parsed=parsed_count,
            restaurants_upserted=upserted_count,
            notes=notes,
        )

    def _build_seed_urls(self, run_input: CatalogRunInput) -> list[str]:
        seed_urls = ["https://www.doordash.com/restaurants-near-me/"]
        city_url = _city_seed_url(run_input.address, run_input.latitude, run_input.longitude)
        if city_url:
            seed_urls.append(city_url)
        for cuisine in self.config.catalog.seed_cuisines:
            slug = _slugify(cuisine)
            if slug:
                seed_urls.append(f"https://www.doordash.com/cuisine/{slug}-near-me/")
        seed_urls.extend(self.config.catalog.seed_urls)
        deduped: list[str] = []
        seen: set[str] = set()
        for url in seed_urls:
            normalized = _normalize_discovery_url(url)
            if normalized in seen:
                continue
            seen.add(normalized)
            deduped.append(normalized)
        return deduped


def build_delivery_location_context(
    *,
    address: str | None,
    latitude: float,
    longitude: float,
    radius_miles: float,
) -> str:
    if address:
        normalized_address = re.sub(r"\s+", " ", address.strip()).lower()
        return f"address:{normalized_address}|radius:{radius_miles:.2f}"
    return f"lat:{latitude:.6f}|lon:{longitude:.6f}|radius:{radius_miles:.2f}"


def _restaurant_dedupe_key(parsed_store) -> str:
    if parsed_store.platform_store_id:
        return f"doordash:{parsed_store.platform_store_id}"
    normalized_name = re.sub(r"[^a-z0-9]+", "-", parsed_store.name.lower()).strip("-")
    normalized_address = re.sub(r"[^a-z0-9]+", "-", parsed_store.address.lower()).strip("-")
    lat = f"{parsed_store.latitude:.4f}" if parsed_store.latitude is not None else "na"
    lon = f"{parsed_store.longitude:.4f}" if parsed_store.longitude is not None else "na"
    return f"fallback:{normalized_name}|{normalized_address}|{lat}|{lon}"


def _enqueue_store_url(
    store_url: str,
    *,
    seen_store_keys: set[str],
    discovered_store_urls: list[str],
    queued_store_urls: deque[str],
) -> bool:
    normalized_store_url = normalize_store_url(store_url)
    store_key = _store_discovery_key(normalized_store_url)
    if store_key in seen_store_keys:
        return False

    seen_store_keys.add(store_key)
    discovered_store_urls.append(normalized_store_url)
    queued_store_urls.append(normalized_store_url)
    return True


def _store_discovery_key(store_url: str) -> str:
    store_id = extract_platform_store_id(store_url)
    if store_id:
        return f"store_id:{store_id}"
    return f"url:{normalize_store_url(store_url)}"


def _normalize_discovery_url(url: str) -> str:
    parsed = urlparse(url)
    scheme = parsed.scheme or "https"
    netloc = parsed.netloc or "www.doordash.com"
    return f"{scheme}://{netloc}{parsed.path.rstrip('/')}/"


def _is_allowed_discovery_url(url: str) -> bool:
    parsed = urlparse(url)
    if "doordash.com" not in parsed.netloc:
        return False
    return any(marker in parsed.path for marker in ("/restaurants-near-me", "/food-delivery/", "/cuisine/"))


def _city_seed_url(address: str | None, latitude: float, longitude: float) -> str | None:
    city_state = _extract_city_and_state(address)
    if city_state is None:
        city_state = _reverse_geocode_city_and_state(latitude, longitude)
    if city_state is None:
        return None
    city, state = city_state
    city_slug = _slugify(city)
    state_slug = _slugify(state)
    if not city_slug or not state_slug:
        return None
    return f"https://www.doordash.com/food-delivery/{city_slug}-{state_slug}-restaurants/"


def _extract_city_and_state(address: str | None) -> tuple[str, str] | None:
    if not address:
        return None
    parts = [part.strip() for part in address.split(",") if part.strip()]
    if len(parts) < 2:
        return None
    city = parts[-2]
    state_part = parts[-1].split()[0].strip().lower()
    if len(state_part) == 2:
        return city, state_part
    if state_part in STATE_ABBREVIATIONS:
        return city, STATE_ABBREVIATIONS[state_part]
    return None


def _reverse_geocode_city_and_state(latitude: float, longitude: float) -> tuple[str, str] | None:
    try:
        response = requests.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={
                "format": "jsonv2",
                "lat": latitude,
                "lon": longitude,
                "zoom": 12,
                "addressdetails": 1,
            },
            headers=NOMINATIM_HEADERS,
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        return None

    address = payload.get("address", {})
    city = (
        address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("municipality")
    )
    state = address.get("state_code") or STATE_ABBREVIATIONS.get(str(address.get("state", "")).lower())
    if city and state:
        return str(city), str(state).lower()
    return None


def _slugify(value: str) -> str:
    lowered = value.lower().strip()
    lowered = lowered.replace("&", "and")
    lowered = re.sub(r"[^a-z0-9]+", "-", lowered)
    return lowered.strip("-")
