from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class CatalogRunInput:
    address: str | None
    latitude: float
    longitude: float
    radius_miles: float
    delivery_location_context: str


@dataclass(slots=True)
class BrowserPageSnapshot:
    requested_url: str
    final_url: str
    title: str
    html: str
    body_text: str
    store_urls: list[str] = field(default_factory=list)
    discovery_urls: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    artifact_path: Path | None = None


@dataclass(slots=True)
class MenuItem:
    name: str
    description: str
    price: float | None
    price_text: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "price": self.price,
            "price_text": self.price_text,
        }


@dataclass(slots=True)
class MenuSection:
    name: str
    items: list[MenuItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "items": [item.to_dict() for item in self.items],
        }


@dataclass(slots=True)
class ParsedStore:
    platform_name: str
    platform_store_id: str | None
    store_url: str
    canonical_store_url: str
    name: str
    address: str
    latitude: float | None
    longitude: float | None
    is_active: bool
    cuisine_labels: list[str]
    explicit_price_tier: int | None
    menu_sections: list[MenuSection]
    raw_store_payload: dict[str, Any]
    raw_menu_payload: dict[str, Any]


@dataclass(slots=True)
class VegetarianInference:
    score: float
    label: str
    evidence: dict[str, Any]


@dataclass(slots=True)
class AttributeInference:
    cuisine: str | None
    secondary_cuisines: list[str]
    price_tier: int | None
    vegetarian: VegetarianInference
    confidence: float


@dataclass(slots=True)
class CatalogRunSummary:
    run_id: int
    restaurants_discovered: int
    restaurants_parsed: int
    restaurants_upserted: int
    export_count: int = 0
    notes: list[str] = field(default_factory=list)
