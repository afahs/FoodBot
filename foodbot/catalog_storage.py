from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from foodbot.catalog_models import AttributeInference, CatalogRunInput, ParsedStore


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS restaurants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    canonical_name TEXT NOT NULL,
    address TEXT NOT NULL,
    lat REAL,
    lon REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS platform_presence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant_id INTEGER NOT NULL,
    platform_name TEXT NOT NULL,
    platform_identity_key TEXT NOT NULL,
    platform_store_id TEXT,
    store_url TEXT NOT NULL,
    delivery_location_context TEXT NOT NULL,
    distance_miles REAL,
    is_active INTEGER NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    raw_store_payload_json TEXT,
    FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE,
    UNIQUE (platform_name, platform_identity_key, delivery_location_context)
);

CREATE TABLE IF NOT EXISTS menu_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant_id INTEGER NOT NULL,
    fetched_at TEXT NOT NULL,
    raw_menu_payload_json TEXT NOT NULL,
    FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS restaurant_attributes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant_id INTEGER NOT NULL,
    cuisine TEXT,
    secondary_cuisines_json TEXT NOT NULL,
    price_tier INTEGER,
    vegetarian_score REAL,
    vegetarian_label TEXT,
    vegetarian_evidence_json TEXT NOT NULL,
    confidence REAL,
    computed_at TEXT NOT NULL,
    FOREIGN KEY (restaurant_id) REFERENCES restaurants(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS run_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_started_at TEXT NOT NULL,
    run_finished_at TEXT,
    input_address TEXT,
    input_lat REAL,
    input_lon REAL,
    radius_miles REAL NOT NULL,
    restaurants_discovered INTEGER NOT NULL DEFAULT 0,
    restaurants_parsed INTEGER NOT NULL DEFAULT 0,
    restaurants_upserted INTEGER NOT NULL DEFAULT 0,
    notes TEXT
);

CREATE INDEX IF NOT EXISTS idx_platform_presence_context
    ON platform_presence (delivery_location_context, is_active, last_seen_at);
CREATE INDEX IF NOT EXISTS idx_menu_snapshots_restaurant
    ON menu_snapshots (restaurant_id, fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_restaurant_attributes_restaurant
    ON restaurant_attributes (restaurant_id, computed_at DESC);
"""


@dataclass(slots=True)
class ExportRow:
    canonical_name: str
    address: str
    lat: float | None
    lon: float | None
    store_url: str
    platform_store_id: str | None
    distance_miles: float | None
    is_active: bool
    cuisine: str | None
    secondary_cuisines_json: str
    price_tier: int | None
    vegetarian_score: float | None
    vegetarian_label: str | None
    vegetarian_evidence_json: str
    last_seen_at: str


class CatalogStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(SCHEMA)

    def start_run(self, run_input: CatalogRunInput) -> int:
        started_at = _utcnow()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO run_history (
                    run_started_at,
                    input_address,
                    input_lat,
                    input_lon,
                    radius_miles
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    started_at,
                    run_input.address,
                    run_input.latitude,
                    run_input.longitude,
                    run_input.radius_miles,
                ),
            )
            return int(cursor.lastrowid)

    def finish_run(
        self,
        run_id: int,
        restaurants_discovered: int,
        restaurants_parsed: int,
        restaurants_upserted: int,
        notes: list[str],
    ) -> None:
        finished_at = _utcnow()
        notes_text = "\n".join(note for note in notes if note).strip()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE run_history
                SET run_finished_at = ?,
                    restaurants_discovered = ?,
                    restaurants_parsed = ?,
                    restaurants_upserted = ?,
                    notes = ?
                WHERE id = ?
                """,
                (
                    finished_at,
                    restaurants_discovered,
                    restaurants_parsed,
                    restaurants_upserted,
                    notes_text,
                    run_id,
                ),
            )

    def upsert_store(
        self,
        dedupe_key: str,
        parsed_store: ParsedStore,
        attributes: AttributeInference,
        delivery_location_context: str,
        distance_miles: float | None,
    ) -> int:
        now = _utcnow()
        with self._connect() as connection:
            restaurant_id = self._upsert_restaurant(connection, dedupe_key, parsed_store, now)
            identity_key = parsed_store.platform_store_id or parsed_store.canonical_store_url
            existing = connection.execute(
                """
                SELECT id, first_seen_at
                FROM platform_presence
                WHERE platform_name = ? AND platform_identity_key = ? AND delivery_location_context = ?
                """,
                (parsed_store.platform_name, identity_key, delivery_location_context),
            ).fetchone()
            first_seen_at = existing["first_seen_at"] if existing else now
            connection.execute(
                """
                INSERT INTO platform_presence (
                    restaurant_id,
                    platform_name,
                    platform_identity_key,
                    platform_store_id,
                    store_url,
                    delivery_location_context,
                    distance_miles,
                    is_active,
                    first_seen_at,
                    last_seen_at,
                    raw_store_payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(platform_name, platform_identity_key, delivery_location_context)
                DO UPDATE SET
                    restaurant_id = excluded.restaurant_id,
                    platform_store_id = excluded.platform_store_id,
                    store_url = excluded.store_url,
                    distance_miles = excluded.distance_miles,
                    is_active = excluded.is_active,
                    last_seen_at = excluded.last_seen_at,
                    raw_store_payload_json = excluded.raw_store_payload_json
                """,
                (
                    restaurant_id,
                    parsed_store.platform_name,
                    identity_key,
                    parsed_store.platform_store_id,
                    parsed_store.canonical_store_url,
                    delivery_location_context,
                    distance_miles,
                    1 if parsed_store.is_active else 0,
                    first_seen_at,
                    now,
                    json.dumps(parsed_store.raw_store_payload, sort_keys=False),
                ),
            )
            connection.execute(
                """
                INSERT INTO menu_snapshots (
                    restaurant_id,
                    fetched_at,
                    raw_menu_payload_json
                ) VALUES (?, ?, ?)
                """,
                (
                    restaurant_id,
                    now,
                    json.dumps(parsed_store.raw_menu_payload, sort_keys=False),
                ),
            )
            connection.execute(
                """
                INSERT INTO restaurant_attributes (
                    restaurant_id,
                    cuisine,
                    secondary_cuisines_json,
                    price_tier,
                    vegetarian_score,
                    vegetarian_label,
                    vegetarian_evidence_json,
                    confidence,
                    computed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    restaurant_id,
                    attributes.cuisine,
                    json.dumps(attributes.secondary_cuisines, sort_keys=False),
                    attributes.price_tier,
                    attributes.vegetarian.score,
                    attributes.vegetarian.label,
                    json.dumps(attributes.vegetarian.evidence, sort_keys=False),
                    attributes.confidence,
                    now,
                ),
            )
            return restaurant_id

    def export_rows(self, delivery_location_context: str) -> list[ExportRow]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    r.canonical_name,
                    r.address,
                    r.lat,
                    r.lon,
                    p.store_url,
                    p.platform_store_id,
                    p.distance_miles,
                    p.is_active,
                    p.last_seen_at,
                    a.cuisine,
                    a.secondary_cuisines_json,
                    a.price_tier,
                    a.vegetarian_score,
                    a.vegetarian_label,
                    a.vegetarian_evidence_json
                FROM restaurants r
                JOIN platform_presence p
                    ON p.restaurant_id = r.id
                LEFT JOIN restaurant_attributes a
                    ON a.id = (
                        SELECT ra.id
                        FROM restaurant_attributes ra
                        WHERE ra.restaurant_id = r.id
                        ORDER BY ra.computed_at DESC
                        LIMIT 1
                    )
                WHERE p.delivery_location_context = ?
                ORDER BY p.distance_miles ASC, r.canonical_name COLLATE NOCASE ASC
                """,
                (delivery_location_context,),
            ).fetchall()
        return [
            ExportRow(
                canonical_name=row["canonical_name"],
                address=row["address"],
                lat=row["lat"],
                lon=row["lon"],
                store_url=row["store_url"],
                platform_store_id=row["platform_store_id"],
                distance_miles=row["distance_miles"],
                is_active=bool(row["is_active"]),
                cuisine=row["cuisine"],
                secondary_cuisines_json=row["secondary_cuisines_json"] or "[]",
                price_tier=row["price_tier"],
                vegetarian_score=row["vegetarian_score"],
                vegetarian_label=row["vegetarian_label"],
                vegetarian_evidence_json=row["vegetarian_evidence_json"] or "{}",
                last_seen_at=row["last_seen_at"],
            )
            for row in rows
        ]

    def latest_run(self, run_input: CatalogRunInput | None = None) -> dict[str, Any] | None:
        query = """
            SELECT *
            FROM run_history
            WHERE run_finished_at IS NOT NULL
        """
        params: list[Any] = []
        if run_input is not None:
            query += """
              AND radius_miles = ?
              AND ((input_address IS NULL AND ? IS NULL) OR input_address = ?)
              AND input_lat = ?
              AND input_lon = ?
            """
            params.extend(
                [
                    run_input.radius_miles,
                    run_input.address,
                    run_input.address,
                    run_input.latitude,
                    run_input.longitude,
                ]
            )
        query += """
            ORDER BY run_finished_at DESC, id DESC
            LIMIT 1
        """
        with self._connect() as connection:
            row = connection.execute(query, tuple(params)).fetchone()
        return dict(row) if row is not None else None

    def _upsert_restaurant(
        self,
        connection: sqlite3.Connection,
        dedupe_key: str,
        parsed_store: ParsedStore,
        now: str,
    ) -> int:
        existing = connection.execute(
            "SELECT id, created_at FROM restaurants WHERE dedupe_key = ?",
            (dedupe_key,),
        ).fetchone()
        if existing is None:
            cursor = connection.execute(
                """
                INSERT INTO restaurants (
                    dedupe_key,
                    canonical_name,
                    address,
                    lat,
                    lon,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dedupe_key,
                    parsed_store.name,
                    parsed_store.address,
                    parsed_store.latitude,
                    parsed_store.longitude,
                    now,
                    now,
                ),
            )
            return int(cursor.lastrowid)

        connection.execute(
            """
            UPDATE restaurants
            SET canonical_name = ?,
                address = ?,
                lat = ?,
                lon = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                parsed_store.name,
                parsed_store.address,
                parsed_store.latitude,
                parsed_store.longitude,
                now,
                existing["id"],
            ),
        )
        return int(existing["id"])

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()
