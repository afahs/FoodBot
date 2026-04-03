from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


def parse_datetime(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"Expected timezone-aware datetime, got {value!r}")
    return parsed


def serialize_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        raise ValueError("Datetime values must be timezone-aware.")
    return value.isoformat()


@dataclass(slots=True)
class Restaurant:
    id: str
    name: str
    address: str
    latitude: float
    longitude: float
    straight_line_distance_miles: float
    doordash_url: str
    google_maps_rating: float | None = None
    doordash_store_id: str | None = None
    google_maps_url: str | None = None
    google_maps_review_count: int | None = None
    google_maps_checked_at: datetime | None = None
    has_vegetarian_option: bool = True
    vegetarian_evidence: str = ""
    vegetarian_score: float | None = None
    vegetarian_label: str | None = None
    cuisine: str | None = None
    price_tier: int | None = None
    tags: list[str] = field(default_factory=list)
    last_verified_at: datetime | None = None
    source: str = "unknown"

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Restaurant":
        return cls(
            id=payload["id"],
            name=payload["name"],
            address=payload["address"],
            latitude=float(payload["latitude"]),
            longitude=float(payload["longitude"]),
            straight_line_distance_miles=float(payload["straight_line_distance_miles"]),
            google_maps_rating=(
                float(payload["google_maps_rating"])
                if payload.get("google_maps_rating") is not None
                else None
            ),
            doordash_url=payload["doordash_url"],
            doordash_store_id=payload.get("doordash_store_id"),
            google_maps_url=payload.get("google_maps_url"),
            google_maps_review_count=(
                int(payload["google_maps_review_count"])
                if payload.get("google_maps_review_count") is not None
                else None
            ),
            google_maps_checked_at=parse_datetime(payload.get("google_maps_checked_at")),
            has_vegetarian_option=bool(payload.get("has_vegetarian_option", True)),
            vegetarian_evidence=payload.get("vegetarian_evidence", ""),
            vegetarian_score=(
                float(payload["vegetarian_score"])
                if payload.get("vegetarian_score") is not None
                else None
            ),
            vegetarian_label=payload.get("vegetarian_label"),
            cuisine=payload.get("cuisine"),
            price_tier=payload.get("price_tier"),
            tags=list(payload.get("tags", [])),
            last_verified_at=parse_datetime(payload.get("last_verified_at")),
            source=payload.get("source", "unknown"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "address": self.address,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "straight_line_distance_miles": self.straight_line_distance_miles,
            "google_maps_rating": self.google_maps_rating,
            "doordash_url": self.doordash_url,
            "doordash_store_id": self.doordash_store_id,
            "google_maps_url": self.google_maps_url,
            "google_maps_review_count": self.google_maps_review_count,
            "google_maps_checked_at": serialize_datetime(self.google_maps_checked_at),
            "has_vegetarian_option": self.has_vegetarian_option,
            "vegetarian_evidence": self.vegetarian_evidence,
            "vegetarian_score": self.vegetarian_score,
            "vegetarian_label": self.vegetarian_label,
            "cuisine": self.cuisine,
            "price_tier": self.price_tier,
            "tags": self.tags,
            "last_verified_at": serialize_datetime(self.last_verified_at),
            "source": self.source,
        }


@dataclass(slots=True)
class AcceptedPick:
    restaurant_id: str
    restaurant_name: str
    accepted_at: datetime
    cycle_id: str

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "AcceptedPick":
        accepted_at = parse_datetime(payload["accepted_at"])
        if accepted_at is None:
            raise ValueError("accepted_at is required.")
        return cls(
            restaurant_id=payload["restaurant_id"],
            restaurant_name=payload["restaurant_name"],
            accepted_at=accepted_at,
            cycle_id=payload["cycle_id"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "restaurant_id": self.restaurant_id,
            "restaurant_name": self.restaurant_name,
            "accepted_at": serialize_datetime(self.accepted_at),
            "cycle_id": self.cycle_id,
        }


@dataclass(slots=True)
class FavoriteEntry:
    restaurant_id: str
    restaurant_name: str
    added_at: datetime
    added_by_user_id: str | None = None
    source_text: str | None = None

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "FavoriteEntry":
        added_at = parse_datetime(payload["added_at"])
        if added_at is None:
            raise ValueError("added_at is required.")
        return cls(
            restaurant_id=payload["restaurant_id"],
            restaurant_name=payload["restaurant_name"],
            added_at=added_at,
            added_by_user_id=payload.get("added_by_user_id"),
            source_text=payload.get("source_text"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "restaurant_id": self.restaurant_id,
            "restaurant_name": self.restaurant_name,
            "added_at": serialize_datetime(self.added_at),
            "added_by_user_id": self.added_by_user_id,
            "source_text": self.source_text,
        }


@dataclass(slots=True)
class PollOption:
    option_index: int
    restaurant_id: str
    restaurant_name: str
    vote_emoji: str
    source: str = "general"

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "PollOption":
        return cls(
            option_index=int(payload["option_index"]),
            restaurant_id=payload["restaurant_id"],
            restaurant_name=payload["restaurant_name"],
            vote_emoji=payload["vote_emoji"],
            source=payload.get("source", "general"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "option_index": self.option_index,
            "restaurant_id": self.restaurant_id,
            "restaurant_name": self.restaurant_name,
            "vote_emoji": self.vote_emoji,
            "source": self.source,
        }


@dataclass(slots=True)
class ActiveCycle:
    cycle_id: str
    started_at: datetime
    deadline_at: datetime
    channel_id: str
    poll_message_ts: str
    poll_options: list[PollOption] = field(default_factory=list)
    final_message_ts: str | None = None
    final_restaurant_id: str | None = None
    final_restaurant_name: str | None = None
    vote_snapshot_due_at: datetime | None = None

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ActiveCycle":
        started_at = parse_datetime(payload["started_at"])
        deadline_at = parse_datetime(payload["deadline_at"])
        if started_at is None or deadline_at is None:
            raise ValueError("started_at and deadline_at are required.")

        poll_options_payload = payload.get("poll_options")
        if poll_options_payload:
            poll_options = [PollOption.from_dict(item) for item in poll_options_payload]
            poll_message_ts = payload.get("poll_message_ts")
        else:
            legacy_restaurant_id = payload.get("current_candidate_restaurant_id")
            legacy_restaurant_name = payload.get("current_candidate_restaurant_name")
            poll_options = []
            if legacy_restaurant_id and legacy_restaurant_name:
                poll_options = [
                    PollOption(
                        option_index=1,
                        restaurant_id=legacy_restaurant_id,
                        restaurant_name=legacy_restaurant_name,
                        vote_emoji="one",
                        source="legacy",
                    )
                ]
            poll_message_ts = payload.get("poll_message_ts") or payload.get("current_candidate_message_ts")

        if poll_message_ts is None:
            raise ValueError("poll_message_ts is required.")

        return cls(
            cycle_id=payload["cycle_id"],
            started_at=started_at,
            deadline_at=deadline_at,
            channel_id=payload["channel_id"],
            poll_message_ts=poll_message_ts,
            poll_options=poll_options,
            final_message_ts=payload.get("final_message_ts"),
            final_restaurant_id=payload.get("final_restaurant_id"),
            final_restaurant_name=payload.get("final_restaurant_name"),
            vote_snapshot_due_at=parse_datetime(payload.get("vote_snapshot_due_at")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle_id": self.cycle_id,
            "started_at": serialize_datetime(self.started_at),
            "deadline_at": serialize_datetime(self.deadline_at),
            "channel_id": self.channel_id,
            "poll_message_ts": self.poll_message_ts,
            "poll_options": [option.to_dict() for option in self.poll_options],
            "final_message_ts": self.final_message_ts,
            "final_restaurant_id": self.final_restaurant_id,
            "final_restaurant_name": self.final_restaurant_name,
            "vote_snapshot_due_at": serialize_datetime(self.vote_snapshot_due_at),
        }


@dataclass(slots=True)
class RuntimeState:
    accepted_history: list[AcceptedPick] = field(default_factory=list)
    active_cycle: ActiveCycle | None = None

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "RuntimeState":
        history = [AcceptedPick.from_dict(item) for item in payload.get("accepted_history", [])]
        active_payload = payload.get("active_cycle")
        active_cycle = ActiveCycle.from_dict(active_payload) if active_payload else None
        return cls(accepted_history=history, active_cycle=active_cycle)

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted_history": [item.to_dict() for item in self.accepted_history],
            "active_cycle": self.active_cycle.to_dict() if self.active_cycle else None,
        }


@dataclass(slots=True)
class SelectionEvent:
    event_type: str
    cycle_id: str
    restaurant_id: str
    restaurant_name: str
    timestamp: datetime
    message_ts: str | None
    reason: str | None = None
    option_index: int | None = None
    unique_reroll_user_ids: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "cycle_id": self.cycle_id,
            "restaurant_id": self.restaurant_id,
            "restaurant_name": self.restaurant_name,
            "timestamp": serialize_datetime(self.timestamp),
            "message_ts": self.message_ts,
            "reason": self.reason,
            "option_index": self.option_index,
            "unique_reroll_user_ids": self.unique_reroll_user_ids,
            "metadata": self.metadata,
        }


@dataclass(slots=True)
class VoteSnapshot:
    cycle_id: str
    restaurant_id: str
    restaurant_name: str
    snapshot_at: datetime
    channel_id: str
    message_ts: str
    thumbs_up_user_ids: list[str]
    thumbs_down_user_ids: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle_id": self.cycle_id,
            "restaurant_id": self.restaurant_id,
            "restaurant_name": self.restaurant_name,
            "snapshot_at": serialize_datetime(self.snapshot_at),
            "channel_id": self.channel_id,
            "message_ts": self.message_ts,
            "thumbs_up_user_ids": self.thumbs_up_user_ids,
            "thumbs_down_user_ids": self.thumbs_down_user_ids,
            "thumbs_up_count": len(self.thumbs_up_user_ids),
            "thumbs_down_count": len(self.thumbs_down_user_ids),
        }
