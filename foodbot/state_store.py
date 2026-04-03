from __future__ import annotations

import json
import os
import re
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from foodbot.config import StorageConfig
from foodbot.models import (
    FavoriteEntry,
    Restaurant,
    RuntimeState,
    SelectionEvent,
    VoteSnapshot,
    serialize_datetime,
)


class StateStore:
    def __init__(self, storage: StorageConfig) -> None:
        self.storage = storage
        self._lock = threading.RLock()

    def load_restaurants(self) -> tuple[datetime | None, list[Restaurant]]:
        payload = self._read_json(self.storage.restaurants_json, {"refreshed_at": None, "restaurants": []})
        refreshed_at = payload.get("refreshed_at")
        parsed = datetime.fromisoformat(refreshed_at) if refreshed_at else None
        restaurants = [Restaurant.from_dict(item) for item in payload.get("restaurants", [])]
        return parsed, restaurants

    def load_restaurant_pool(self) -> tuple[datetime | None, list[Restaurant]]:
        payload = self._read_json(self.storage.restaurants_pool_json, {"refreshed_at": None, "restaurants": []})
        refreshed_at = payload.get("refreshed_at")
        parsed = datetime.fromisoformat(refreshed_at) if refreshed_at else None
        restaurants = [Restaurant.from_dict(item) for item in payload.get("restaurants", [])]
        return parsed, restaurants

    def load_resolver_cache(self) -> dict[str, Any]:
        return self._read_json(
            self.storage.resolver_cache_json,
            {"updated_at": None, "entries": {}},
        )

    def save_restaurants(self, restaurants: list[Restaurant], refreshed_at: datetime) -> None:
        payload = {
            "refreshed_at": serialize_datetime(refreshed_at),
            "restaurants": [restaurant.to_dict() for restaurant in restaurants],
        }
        self._write_json(self.storage.restaurants_json, payload)

    def save_restaurant_pool(self, restaurants: list[Restaurant], refreshed_at: datetime) -> None:
        payload = {
            "refreshed_at": serialize_datetime(refreshed_at),
            "restaurants": [restaurant.to_dict() for restaurant in restaurants],
        }
        self._write_json(self.storage.restaurants_pool_json, payload)

    def save_resolver_cache(self, payload: dict[str, Any]) -> None:
        self._write_json(self.storage.resolver_cache_json, payload)

    def export_restaurants_text(
        self,
        restaurants: list[Restaurant],
        refreshed_at: datetime,
        archive_copy: bool = False,
    ) -> None:
        lines = [f"Restaurant refresh: {serialize_datetime(refreshed_at)}", ""]
        for restaurant in restaurants:
            lines.extend(
                [
                    f"Name: {restaurant.name}",
                    f"Address: {restaurant.address}",
                    f"Distance (mi): {restaurant.straight_line_distance_miles:.2f}",
                    (
                        f"Google Maps rating: {restaurant.google_maps_rating:.1f}"
                        if restaurant.google_maps_rating is not None
                        else "Google Maps rating: Unknown"
                    ),
                    f"DoorDash: {restaurant.doordash_url}",
                    f"Cuisine: {restaurant.cuisine or 'Unknown'}",
                    f"Price tier: {restaurant.price_tier if restaurant.price_tier is not None else 'Unknown'}",
                    (
                        "Vegetarian score: "
                        f"{restaurant.vegetarian_score:.2f} ({restaurant.vegetarian_label or 'unknown'})"
                        if restaurant.vegetarian_score is not None
                        else "Vegetarian score: Unknown"
                    ),
                    f"Vegetarian evidence: {restaurant.vegetarian_evidence or 'Not captured'}",
                    f"Last verified: {serialize_datetime(restaurant.last_verified_at) or 'Unknown'}",
                    "",
                ]
            )

        content = "\n".join(lines).rstrip() + "\n"
        self._write_text(self.storage.restaurants_text, content)

        if archive_copy:
            stem = self.storage.restaurants_text.stem
            suffix = self.storage.restaurants_text.suffix
            archive_name = f"{stem}_{refreshed_at.date().isoformat()}{suffix}"
            archive_path = self.storage.restaurants_text.with_name(archive_name)
            self._write_text(archive_path, content)
        self._prune_restaurant_text_archives(refreshed_at)

    def load_runtime_state(self) -> RuntimeState:
        payload = self._read_json(self.storage.runtime_state, {"accepted_history": [], "active_cycle": None})
        return RuntimeState.from_dict(payload)

    def save_runtime_state(self, runtime_state: RuntimeState) -> None:
        self._write_json(self.storage.runtime_state, runtime_state.to_dict())

    def load_favorites(self) -> list[FavoriteEntry]:
        payload = self._read_json(self.storage.favorites_json, {"favorites": []})
        return [FavoriteEntry.from_dict(item) for item in payload.get("favorites", [])]

    def save_favorites(self, favorites: list[FavoriteEntry]) -> None:
        payload = {"favorites": [item.to_dict() for item in favorites]}
        self._write_json(self.storage.favorites_json, payload)

    def load_manual_overrides(self) -> dict[str, Any]:
        return self._read_json(
            self.storage.manual_overrides,
            {"exclude_ids": [], "include": [], "overrides": {}},
        )

    def append_selection_event(self, event: SelectionEvent) -> None:
        self._append_jsonl(self.storage.selection_history, event.to_dict())

    def append_vote_snapshot(self, snapshot: VoteSnapshot) -> None:
        self._append_jsonl(self.storage.vote_snapshots, snapshot.to_dict())

    def _read_json(self, path: Path, default: Any) -> Any:
        with self._lock:
            if not path.exists():
                return default
            text = path.read_text(encoding="utf-8").strip()
            if not text:
                return default
            return json.loads(text)

    def _write_json(self, path: Path, payload: Any) -> None:
        text = json.dumps(payload, indent=2, sort_keys=False) + "\n"
        self._write_text(path, text)

    def _write_text(self, path: Path, text: str) -> None:
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = path.with_suffix(path.suffix + ".tmp")
            temp_path.write_text(text, encoding="utf-8")
            os.replace(temp_path, path)

    def _append_jsonl(self, path: Path, payload: Any) -> None:
        line = json.dumps(payload, sort_keys=False)
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.write("\n")

    def _prune_restaurant_text_archives(
        self,
        refreshed_at: datetime,
        *,
        retention_days: int = 30,
    ) -> None:
        cutoff_date = refreshed_at.date() - timedelta(days=retention_days)
        stem = self.storage.restaurants_text.stem
        suffix = re.escape(self.storage.restaurants_text.suffix)
        pattern = re.compile(rf"^{re.escape(stem)}_(?P<archive_date>\d{{4}}-\d{{2}}-\d{{2}}){suffix}$")

        with self._lock:
            parent = self.storage.restaurants_text.parent
            if not parent.exists():
                return
            for path in parent.iterdir():
                if not path.is_file():
                    continue
                match = pattern.fullmatch(path.name)
                if match is None:
                    continue
                try:
                    archive_date = date.fromisoformat(match.group("archive_date"))
                except ValueError:
                    continue
                if archive_date < cutoff_date:
                    path.unlink(missing_ok=True)
