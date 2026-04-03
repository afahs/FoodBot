from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

from foodbot.catalog_enrichment import infer_attributes
from foodbot.catalog_parser import parse_store_page
from foodbot.catalog_storage import ExportRow
from foodbot.config import load_config
from foodbot.geo import haversine_miles
from foodbot.restaurant_refresh import RestaurantRefreshService
from foodbot.state_store import StateStore


TITLE_RE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)
STORE_ID_PATTERNS = (
    re.compile(r'"storeId":"(\d+)"'),
    re.compile(r'"storeId":(\d+)'),
    re.compile(r"u14=(\d+)"),
)


def _extract_title(html_text: str) -> str:
    match = TITLE_RE.search(html_text)
    if not match:
        return ""
    return match.group(1).strip()


def _extract_store_id(html_text: str) -> str | None:
    for pattern in STORE_ID_PATTERNS:
        match = pattern.search(html_text)
        if match:
            return match.group(1)
    return None


def _build_export_rows(
    config_path: Path,
    artifact_dir: Path,
    *,
    progress_every: int = 100,
) -> tuple[datetime, list[ExportRow]]:
    config = load_config(config_path)
    rows_by_key: dict[str, ExportRow] = {}
    latest_mtime: datetime | None = None

    paths = sorted((artifact_dir / "stores").glob("*.html"))
    total = len(paths)
    print(f"Scanning {total} cached store pages from {artifact_dir}...", flush=True)

    for index, path in enumerate(paths, start=1):
        html_text = path.read_text(encoding="utf-8", errors="ignore")
        title = _extract_title(html_text)
        store_id = _extract_store_id(html_text)
        final_url = f"https://www.doordash.com/store/{store_id}/" if store_id else f"https://www.doordash.com/store/{path.stem}/"
        parsed = parse_store_page(html_text, final_url, title)
        if parsed is None or not parsed.name:
            continue
        if parsed.latitude is None or parsed.longitude is None:
            continue

        distance_miles = haversine_miles(
            config.location.latitude,
            config.location.longitude,
            parsed.latitude,
            parsed.longitude,
        )
        if distance_miles > config.location.max_distance_miles:
            continue

        attributes = infer_attributes(parsed)
        row = ExportRow(
            canonical_name=parsed.name,
            address=parsed.address,
            lat=parsed.latitude,
            lon=parsed.longitude,
            store_url=parsed.canonical_store_url,
            platform_store_id=parsed.platform_store_id,
            distance_miles=round(distance_miles, 3),
            is_active=parsed.is_active,
            cuisine=attributes.cuisine,
            secondary_cuisines_json=json.dumps(attributes.secondary_cuisines, sort_keys=False),
            price_tier=attributes.price_tier,
            vegetarian_score=attributes.vegetarian.score,
            vegetarian_label=attributes.vegetarian.label,
            vegetarian_evidence_json=json.dumps(attributes.vegetarian.evidence, sort_keys=False),
            last_seen_at=datetime.now(config.schedule.tzinfo).isoformat(),
        )

        dedupe_key = row.platform_store_id or f"{row.canonical_name.lower()}|{row.address.lower()}"
        rows_by_key[dedupe_key] = row

        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=config.schedule.tzinfo)
        latest_mtime = max(latest_mtime, mtime) if latest_mtime is not None else mtime
        if index % progress_every == 0:
            print(
                f"Processed {index}/{total} store pages, kept {len(rows_by_key)} in-radius restaurants so far...",
                flush=True,
            )

    if latest_mtime is None:
        latest_mtime = datetime.now(config.schedule.tzinfo)

    rows = list(rows_by_key.values())
    rows.sort(key=lambda item: (item.distance_miles if item.distance_miles is not None else 9999.0, item.canonical_name.lower()))
    return latest_mtime, rows


def rebuild_from_artifacts(config_path: Path, artifact_dir: Path) -> None:
    config = load_config(config_path)
    store = StateStore(config.storage)
    service = RestaurantRefreshService(config, store)
    refreshed_at, rows = _build_export_rows(config_path, artifact_dir)

    pool_restaurants, _ = service._build_distance_pool(rows, refreshed_at)
    filtered, _ = service._apply_selection_filters(pool_restaurants)
    curated, _ = service._apply_post_generation_filters(filtered)
    rated, _ = service.google_maps_ratings.enrich_and_filter(curated, refreshed_at)
    final = service._apply_manual_overrides(rated)

    pool_restaurants.sort(key=lambda item: (item.straight_line_distance_miles, item.name.lower()))
    final.sort(key=lambda item: (item.straight_line_distance_miles, item.name.lower()))

    store.save_restaurant_pool(pool_restaurants, refreshed_at)
    store.save_restaurants(final, refreshed_at)
    store.export_restaurants_text(
        final,
        refreshed_at,
        archive_copy=config.refresh.archive_text_exports,
    )

    pool_names = {restaurant.name for restaurant in pool_restaurants}
    final_names = {restaurant.name for restaurant in final}
    print(f"Artifact refresh source: {artifact_dir}")
    print(f"Artifact snapshot time: {refreshed_at.isoformat()}")
    print(f"Pool restaurants: {len(pool_restaurants)}")
    print(f"Final restaurants: {len(final)}")
    print(f"Afghan Burrito in pool: {'Afghan Burrito' in pool_names}")
    print(f"Afghan Burrito in final: {'Afghan Burrito' in final_names}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Rebuild FoodBot restaurant exports from cached DoorDash store artifacts.")
    parser.add_argument("--config", required=True, help="Path to config JSON.")
    parser.add_argument(
        "--artifact-dir",
        required=True,
        help="Path to a catalog artifact run directory, e.g. data/catalog_artifacts/run_3.",
    )
    args = parser.parse_args()
    rebuild_from_artifacts(Path(args.config).resolve(), Path(args.artifact_dir).resolve())


if __name__ == "__main__":
    main()
