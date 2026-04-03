from __future__ import annotations

import random
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from foodbot.app import FoodBotApplication
from foodbot.catalog_storage import ExportRow
from foodbot.config import StorageConfig
from foodbot.cycle_manager import CycleManager
from foodbot.favorite_manager import FavoriteManager
from foodbot.google_maps_ratings import GoogleMapsRatingResolver
from foodbot.models import AcceptedPick, ActiveCycle, FavoriteEntry, PollOption, Restaurant
from foodbot.restaurant_refresh import RestaurantRefreshService
from foodbot.selection_engine import SelectionEngine
from foodbot.state_store import StateStore


TEST_TZ = ZoneInfo("America/Los_Angeles")


def make_restaurant(name: str, slug: str, distance: float = 1.0) -> Restaurant:
    return Restaurant(
        id=slug,
        name=name,
        address="1 Test St",
        latitude=37.87,
        longitude=-122.26,
        straight_line_distance_miles=distance,
        doordash_url=f"https://example.com/{slug}",
        cuisine="Test",
    )


def make_storage(root: Path) -> StorageConfig:
    return StorageConfig(
        restaurants_json=root / "restaurants.json",
        restaurants_pool_json=root / "restaurants_pool.json",
        resolver_cache_json=root / "resolver_cache.json",
        restaurants_text=root / "restaurants.txt",
        favorites_json=root / "favorites.json",
        runtime_state=root / "runtime_state.json",
        selection_history=root / "selection_history.jsonl",
        vote_snapshots=root / "vote_snapshots.jsonl",
        manual_overrides=root / "manual_overrides.json",
        catalog_db=root / "catalog.sqlite3",
        catalog_artifacts_dir=root / "catalog_artifacts",
    )


class SelectionEngineTests(unittest.TestCase):
    def test_choose_weekly_poll_options_includes_one_favourite_and_skips_recent_when_possible(self) -> None:
        restaurants = [
            make_restaurant("Alpha Cafe", "alpha"),
            make_restaurant("Bravo Thai", "bravo"),
            make_restaurant("Charlie Pizza", "charlie"),
            make_restaurant("Delta Deli", "delta"),
            make_restaurant("Echo Burrito", "echo"),
        ]
        accepted_history = [
            AcceptedPick(
                restaurant_id="alpha",
                restaurant_name="Alpha Cafe",
                accepted_at=datetime(2026, 3, 20, 12, 0, tzinfo=TEST_TZ),
                cycle_id="cycle-1",
            )
        ]

        engine = SelectionEngine(random.Random(7))
        decision = engine.choose_weekly_poll_options(
            restaurants=restaurants,
            accepted_history=accepted_history,
            cooldown_size=2,
            favorite_restaurant_ids=["delta"],
            option_count=3,
        )

        option_ids = [option.restaurant.id for option in decision.options]
        self.assertEqual(len(option_ids), 3)
        self.assertEqual(len(set(option_ids)), 3)
        self.assertNotIn("alpha", option_ids)
        self.assertEqual(sum(option.source == "favorite" for option in decision.options), 1)
        self.assertIn("delta", option_ids)


class FavoriteManagerTests(unittest.TestCase):
    def test_is_list_request_recognizes_common_phrases(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            storage = make_storage(Path(tempdir))
            manager = FavoriteManager(StateStore(storage))

            self.assertTrue(manager.is_list_request("<@U123> list favourites"))
            self.assertTrue(manager.is_list_request("<@U123> show favorites please"))
            self.assertFalse(manager.is_list_request("<@U123> add North Beach Pizza"))

    def test_list_favorites_returns_alphabetical_order(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            storage = make_storage(Path(tempdir))
            store = StateStore(storage)
            store.save_favorites(
                [
                    FavoriteEntry(
                        restaurant_id="zulu",
                        restaurant_name="Zulu Diner",
                        added_at=datetime(2026, 3, 27, 10, 0, tzinfo=TEST_TZ),
                    ),
                    FavoriteEntry(
                        restaurant_id="alpha",
                        restaurant_name="Alpha Cafe",
                        added_at=datetime(2026, 3, 27, 10, 5, tzinfo=TEST_TZ),
                    ),
                ]
            )

            manager = FavoriteManager(store)

            self.assertEqual(
                [entry.restaurant_name for entry in manager.list_favorites()],
                ["Alpha Cafe", "Zulu Diner"],
            )

    def test_add_from_mention_accepts_fuzzy_match_and_prevents_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            storage = make_storage(Path(tempdir))
            store = StateStore(storage)
            restaurants = [
                make_restaurant("Gypsy's Trattoria Italiana", "gypsys"),
                make_restaurant("North Beach Pizza", "north-beach"),
            ]
            store.save_restaurants(restaurants, datetime(2026, 3, 27, 10, 0, tzinfo=TEST_TZ))

            manager = FavoriteManager(store)
            result = manager.add_from_mention(
                "<@U123> add Gypsys Trattoria Italiana",
                requested_at=datetime(2026, 3, 27, 11, 0, tzinfo=TEST_TZ),
                requested_by_user_id="U123",
            )

            self.assertEqual(result.status, "added")
            self.assertEqual(result.restaurant_name, "Gypsy's Trattoria Italiana")
            favorites = store.load_favorites()
            self.assertEqual(len(favorites), 1)
            self.assertEqual(favorites[0].restaurant_id, "gypsys")

            duplicate = manager.add_from_mention(
                "<@U123> please add gypsy trattoria italiana",
                requested_at=datetime(2026, 3, 27, 11, 5, tzinfo=TEST_TZ),
                requested_by_user_id="U123",
            )
            self.assertEqual(duplicate.status, "already_present")

    def test_add_from_mention_rejects_unknown_restaurant(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            storage = make_storage(Path(tempdir))
            store = StateStore(storage)
            store.save_restaurants(
                [make_restaurant("North Beach Pizza", "north-beach")],
                datetime(2026, 3, 27, 10, 0, tzinfo=TEST_TZ),
            )

            manager = FavoriteManager(store)
            result = manager.add_from_mention(
                "<@U123> add Totally Made Up Place",
                requested_at=datetime(2026, 3, 27, 11, 0, tzinfo=TEST_TZ),
                requested_by_user_id="U123",
            )

            self.assertEqual(result.status, "not_found")
            self.assertEqual(store.load_favorites(), [])


class RestaurantRefreshServiceTests(unittest.TestCase):
    def test_export_restaurants_text_prunes_archives_older_than_thirty_days(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            storage = make_storage(Path(tempdir))
            store = StateStore(storage)
            refreshed_at = datetime(2026, 3, 27, 12, 0, tzinfo=TEST_TZ)
            old_archive = storage.restaurants_text.with_name("restaurants_2026-02-20.txt")
            recent_archive = storage.restaurants_text.with_name("restaurants_2026-03-10.txt")
            non_archive = storage.restaurants_text.with_name("restaurants_notes.txt")

            old_archive.write_text("old\n", encoding="utf-8")
            recent_archive.write_text("recent\n", encoding="utf-8")
            non_archive.write_text("notes\n", encoding="utf-8")

            store.export_restaurants_text(
                [make_restaurant("Alpha Cafe", "alpha")],
                refreshed_at,
                archive_copy=True,
            )

            self.assertFalse(old_archive.exists())
            self.assertTrue(recent_archive.exists())
            self.assertTrue(non_archive.exists())
            self.assertTrue(storage.restaurants_text.exists())
            self.assertTrue(storage.restaurants_text.with_name("restaurants_2026-03-27.txt").exists())

    def test_add_suggested_restaurant_persists_catalog_match(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            storage = make_storage(Path(tempdir))
            store = StateStore(storage)
            refreshed_at = datetime(2026, 3, 27, 12, 0, tzinfo=TEST_TZ)
            store.save_restaurants([], refreshed_at)
            store.save_restaurant_pool([], refreshed_at)

            service = RestaurantRefreshService.__new__(RestaurantRefreshService)
            service.config = SimpleNamespace(
                location=SimpleNamespace(
                    address="341 Campbell Hall, University of California, Berkeley, CA 94720",
                    latitude=37.8731,
                    longitude=-122.2571,
                    max_distance_miles=5.0,
                ),
                schedule=SimpleNamespace(tzinfo=TEST_TZ),
                filters=SimpleNamespace(
                    require_doordash=True,
                    require_vegetarian=True,
                    minimum_vegetarian_score=0.35,
                    minimum_google_maps_rating=3.0,
                    max_price_tier=None,
                    excluded_cuisines=[],
                    excluded_chains=[],
                    exclude_cafes=False,
                    exclude_ice_cream_shops=False,
                    exclude_ghost_kitchens=False,
                    ghost_kitchen_name_terms=[],
                    ghost_kitchen_shared_address_threshold=5,
                ),
                refresh=SimpleNamespace(archive_text_exports=False),
                storage=storage,
                catalog=SimpleNamespace(),
            )
            service.store = store
            service.catalog = SimpleNamespace(
                export_rows=lambda **kwargs: (
                    SimpleNamespace(),
                    [
                        ExportRow(
                            canonical_name="Test Thai House",
                            address="123 Test St, Berkeley, CA 94720",
                            lat=37.872,
                            lon=-122.259,
                            store_url="https://www.doordash.com/store/test-thai-house-123/",
                            platform_store_id="123",
                            distance_miles=0.7,
                            is_active=True,
                            cuisine="Thai",
                            secondary_cuisines_json='["Noodles"]',
                            price_tier=2,
                            vegetarian_score=0.9,
                            vegetarian_label="strong",
                            vegetarian_evidence_json='{"section_hits":["Vegetarian Specials"]}',
                            last_seen_at=refreshed_at.isoformat(),
                        )
                    ],
                )
            )
            service.google_maps_ratings = SimpleNamespace(
                enrich_and_filter=lambda restaurants, checked_at: (restaurants, {})
            )
            service.logger = SimpleNamespace(
                warning=lambda *args, **kwargs: None,
                debug=lambda *args, **kwargs: None,
            )

            result = service.add_suggested_restaurant("test thai", refreshed_at=refreshed_at)

            self.assertEqual(result.status, "added")
            self.assertIsNotNone(result.restaurant)
            self.assertEqual(result.restaurant.name, "Test Thai House")
            _, restaurants = store.load_restaurants()
            _, pool = store.load_restaurant_pool()
            self.assertEqual([restaurant.name for restaurant in restaurants], ["Test Thai House"])
            self.assertEqual([restaurant.name for restaurant in pool], ["Test Thai House"])


class FoodBotApplicationMentionTests(unittest.TestCase):
    def test_handle_app_mention_lists_favorites_in_thread(self) -> None:
        app = FoodBotApplication.__new__(FoodBotApplication)
        app.favorite_manager = SimpleNamespace(
            is_list_request=lambda text: True,
            list_favorites=lambda: [
                FavoriteEntry(
                    restaurant_id="alpha",
                    restaurant_name="Alpha Cafe",
                    added_at=datetime(2026, 3, 27, 10, 0, tzinfo=TEST_TZ),
                ),
                FavoriteEntry(
                    restaurant_id="zulu",
                    restaurant_name="Zulu Diner",
                    added_at=datetime(2026, 3, 27, 10, 5, tzinfo=TEST_TZ),
                ),
            ],
        )
        posted: dict[str, str] = {}

        def post_message(channel_id: str, text: str, thread_ts: str | None = None) -> str:
            posted["channel_id"] = channel_id
            posted["text"] = text
            posted["thread_ts"] = thread_ts or ""
            return "123.45"

        app.slack = SimpleNamespace(post_message=post_message)

        app._handle_app_mention({"channel": "C123", "ts": "456.78", "text": "<@U123> list favourites"})

        self.assertEqual(posted["channel_id"], "C123")
        self.assertEqual(posted["thread_ts"], "456.78")
        self.assertEqual(
            posted["text"],
            "*Favourites list (2):*\n- Alpha Cafe\n- Zulu Diner",
        )

    def test_handle_app_mention_adds_suggested_restaurant_found_on_doordash(self) -> None:
        app = FoodBotApplication.__new__(FoodBotApplication)
        requested_at = datetime(2026, 3, 27, 18, 0, tzinfo=TEST_TZ)
        app.favorite_manager = SimpleNamespace(
            is_list_request=lambda text: False,
            add_from_mention=lambda *args, **kwargs: SimpleNamespace(status="not_found", query_text="New Thai Spot"),
            add_restaurant=lambda *args, **kwargs: SimpleNamespace(status="added"),
        )
        app.refresh_service = SimpleNamespace(
            add_suggested_restaurant=lambda query_text, refreshed_at: SimpleNamespace(
                status="added",
                restaurant=make_restaurant("New Thai Spot", "new-thai"),
            )
        )
        app.scheduler = SimpleNamespace(now=lambda: requested_at)
        posted: dict[str, str] = {}

        def post_message(channel_id: str, text: str, thread_ts: str | None = None) -> str:
            posted["channel_id"] = channel_id
            posted["text"] = text
            posted["thread_ts"] = thread_ts or ""
            return "123.45"

        app.slack = SimpleNamespace(post_message=post_message)

        app._handle_app_mention({"channel": "C123", "ts": "456.78", "text": "<@U123> New Thai Spot", "user": "U123"})

        self.assertEqual(posted["channel_id"], "C123")
        self.assertEqual(posted["thread_ts"], "456.78")
        self.assertEqual(
            posted["text"],
            "*New Thai Spot* was found on DoorDash and has been added to the restaurants list and the favourites list.",
        )


class CycleManagerPollTests(unittest.TestCase):
    def test_compute_poll_outcome_ignores_multi_votes(self) -> None:
        reactions = {
            "one": {"U1", "U2", "U4"},
            "two": {"U3", "U4"},
            "three": {"U5"},
        }
        manager = CycleManager(
            config=SimpleNamespace(),
            store=SimpleNamespace(),
            slack=SimpleNamespace(fetch_message_reactions=lambda channel_id, message_ts: reactions),
            scheduler=SimpleNamespace(),
            selector=SelectionEngine(random.Random(1)),
            vote_collector=SimpleNamespace(),
        )
        cycle = ActiveCycle(
            cycle_id="cycle-1",
            started_at=datetime(2026, 3, 27, 10, 0, tzinfo=TEST_TZ),
            deadline_at=datetime(2026, 3, 27, 12, 0, tzinfo=TEST_TZ),
            channel_id="C123",
            poll_message_ts="123.45",
            poll_options=[
                PollOption(option_index=1, restaurant_id="alpha", restaurant_name="Alpha", vote_emoji="one"),
                PollOption(option_index=2, restaurant_id="bravo", restaurant_name="Bravo", vote_emoji="two"),
                PollOption(option_index=3, restaurant_id="charlie", restaurant_name="Charlie", vote_emoji="three"),
            ],
        )

        outcome = manager._compute_poll_outcome(cycle)

        self.assertEqual(outcome.vote_counts, {1: 2, 2: 1, 3: 1})
        self.assertEqual(outcome.ignored_multi_vote_user_ids, ["U4"])
        self.assertEqual(outcome.selection_reason, "poll_clear_winner")
        self.assertEqual(outcome.winner.option_index, 1)

    def test_compute_poll_outcome_marks_ties_for_random_pick(self) -> None:
        reactions = {
            "one": {"U1"},
            "two": {"U2"},
            "three": set(),
        }
        manager = CycleManager(
            config=SimpleNamespace(),
            store=SimpleNamespace(),
            slack=SimpleNamespace(fetch_message_reactions=lambda channel_id, message_ts: reactions),
            scheduler=SimpleNamespace(),
            selector=SelectionEngine(random.Random(0)),
            vote_collector=SimpleNamespace(),
        )
        cycle = ActiveCycle(
            cycle_id="cycle-2",
            started_at=datetime(2026, 3, 27, 10, 0, tzinfo=TEST_TZ),
            deadline_at=datetime(2026, 3, 27, 12, 0, tzinfo=TEST_TZ),
            channel_id="C123",
            poll_message_ts="123.46",
            poll_options=[
                PollOption(option_index=1, restaurant_id="alpha", restaurant_name="Alpha", vote_emoji="one"),
                PollOption(option_index=2, restaurant_id="bravo", restaurant_name="Bravo", vote_emoji="two"),
                PollOption(option_index=3, restaurant_id="charlie", restaurant_name="Charlie", vote_emoji="three"),
            ],
        )

        outcome = manager._compute_poll_outcome(cycle)

        self.assertEqual(outcome.selection_reason, "poll_tie_random_pick")
        self.assertEqual({option.option_index for option in outcome.tied_options}, {1, 2})
        self.assertIn(outcome.winner.option_index, {1, 2})

    def test_format_poll_message_uses_google_maps_rating_when_available(self) -> None:
        manager = CycleManager(
            config=SimpleNamespace(
                schedule=SimpleNamespace(tzinfo=TEST_TZ),
            ),
            store=SimpleNamespace(),
            slack=SimpleNamespace(),
            scheduler=SimpleNamespace(),
            selector=SimpleNamespace(),
            vote_collector=SimpleNamespace(),
        )
        rated = make_restaurant("Rated Place", "rated")
        unrated = make_restaurant("Unrated Place", "unrated")
        rated.google_maps_rating = 4.4
        poll_options = [
            PollOption(option_index=1, restaurant_id="rated", restaurant_name="Rated Place", vote_emoji="one"),
            PollOption(option_index=2, restaurant_id="unrated", restaurant_name="Unrated Place", vote_emoji="two"),
        ]

        message = manager._format_poll_message(
            poll_options,
            {"rated": rated, "unrated": unrated},
            datetime(2026, 3, 27, 12, 0, tzinfo=TEST_TZ),
        )

        self.assertIn("4.4 stars", message)
        self.assertIn("Google Maps rating unavailable", message)


class GoogleMapsRatingResolverTests(unittest.TestCase):
    def test_extract_rating_prefers_google_star_label(self) -> None:
        resolver = GoogleMapsRatingResolver(
            config=SimpleNamespace(
                filters=SimpleNamespace(minimum_google_maps_rating=3.0),
                refresh=SimpleNamespace(max_lookups_per_run=0, recheck_days=30),
                catalog=SimpleNamespace(
                    browser_executable_path=None,
                    headless=True,
                    min_delay_seconds=0.0,
                    max_delay_seconds=0.0,
                    settle_timeout_ms=0,
                    page_timeout_ms=0,
                ),
            ),
            store=SimpleNamespace(),
        )
        body_text = (
            "Gypsy's Trattoria Italiana\n"
            "4.4\n"
            "Italian restaurant\n"
        )

        rating = resolver._extract_rating(body_text, ["4.4 stars ", "Write a review"])

        self.assertEqual(rating, 4.4)

    def test_enrich_and_filter_excludes_cached_sub_three_star_restaurants(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            storage = make_storage(Path(tempdir))
            store = StateStore(storage)
            resolver = GoogleMapsRatingResolver(
                config=SimpleNamespace(
                    filters=SimpleNamespace(minimum_google_maps_rating=3.0),
                    refresh=SimpleNamespace(max_lookups_per_run=0, recheck_days=30),
                    catalog=SimpleNamespace(
                        browser_executable_path=None,
                        headless=True,
                        min_delay_seconds=0.0,
                        max_delay_seconds=0.0,
                        settle_timeout_ms=0,
                        page_timeout_ms=0,
                    ),
                ),
                store=store,
            )
            checked_at = datetime(2026, 3, 27, 12, 0, tzinfo=TEST_TZ)
            store.save_resolver_cache(
                {
                    "updated_at": checked_at.isoformat(),
                    "entries": {},
                    "google_maps_ratings": {
                        "low-rated": {
                            "status": "matched",
                            "checked_at": checked_at.isoformat(),
                            "rating": 2.8,
                            "review_count": 10,
                            "google_maps_url": "https://www.google.com/maps/place/Low",
                            "last_error": None,
                        },
                        "unrated": {
                            "status": "no_rating",
                            "checked_at": checked_at.isoformat(),
                            "rating": None,
                            "review_count": None,
                            "google_maps_url": "https://www.google.com/maps/place/Unknown",
                            "last_error": None,
                        },
                        "healthy": {
                            "status": "matched",
                            "checked_at": checked_at.isoformat(),
                            "rating": 4.6,
                            "review_count": 42,
                            "google_maps_url": "https://www.google.com/maps/place/Healthy",
                            "last_error": None,
                        },
                    },
                }
            )

            restaurants = [
                make_restaurant("Low Rated", "low-rated"),
                make_restaurant("Unrated", "unrated"),
                make_restaurant("Healthy", "healthy"),
            ]
            filtered, exclusions = resolver.enrich_and_filter(restaurants, checked_at)

            self.assertEqual([restaurant.id for restaurant in filtered], ["unrated", "healthy"])
            self.assertEqual(exclusions["google_maps_rating_too_low"], 1)
            self.assertEqual(filtered[0].google_maps_rating, None)


if __name__ == "__main__":
    unittest.main()
