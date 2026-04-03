# FoodBot

FoodBot has two distinct jobs:

- a monthly browser-backed DoorDash catalog snapshot for one fixed delivery location
- a weekly Slack lunch bot that reads the exported restaurant list

The monthly pipeline treats DoorDash as the availability source of truth. It crawls discovery pages, visits store pages, parses structured metadata, infers cuisine/price/vegetarian support, upserts normalized records into SQLite, and exports the filtered restaurant list back into `data/restaurants.json` for the existing bot flow.

## Setup

Install Python dependencies and the Playwright browser runtime:

```bash
python -m pip install -r requirements.txt
python -m playwright install chromium
```

If you plan to run the Slack bot, also set:

```powershell
$env:SLACK_BOT_TOKEN="xoxb-..."
$env:SLACK_APP_TOKEN="xapp-..."
```

## Configuration

Copy `config/config.example.json` to `config/config.json` and set:

- `location.address` or `location.latitude` / `location.longitude`
- `location.max_distance_miles`
- `schedule.monthly_scrape_day_of_month` and `schedule.monthly_scrape_time`
- `storage.catalog_db` for the SQLite snapshot
- `storage.catalog_artifacts_dir` for saved HTML artifacts
- `refresh.archive_text_exports` if you want dated text snapshots kept for the last 30 days
- `filters.minimum_vegetarian_score` for export filtering
- `filters.minimum_google_maps_rating` to exclude restaurants with confirmed low Google Maps ratings
- `catalog.*` for discovery limits, retries, delays, and browser behavior
- `refresh.manual_only` to `false` if the long-running bot process should schedule the monthly scrape automatically

Important outputs:

- `data/doordash_catalog.sqlite3`: normalized monthly snapshot
- `data/catalog_artifacts/`: raw HTML artifacts for debugging parser failures
- `data/restaurants_pool.json`: exported in-radius pool before final filtering overrides
- `data/restaurants.json`: filtered list used by the Slack bot
- `data/restaurants_latest.txt`: human-readable export of the filtered list
- `data/restaurants_latest_YYYY-MM-DD.txt`: optional dated text snapshots retained for 30 days
- `data/resolver_cache.json`: cached Google Maps rating lookups plus other resolver state
- `data/favorites.json`: saved favourites used to guarantee one favourite slot in the weekly poll when possible

## Commands

```bash
python -m foodbot.cli build-catalog
python -m foodbot.cli refresh-restaurants
python -m foodbot.cli diagnose-refresh
python -m foodbot.cli dry-run-pick
python -m foodbot.cli send-test-message
python -m foodbot.cli trigger-now
python -m foodbot.cli post-intro
python -m foodbot.cli run-bot
```

Command intent:

- `build-catalog` runs only the monthly DoorDash snapshot and updates SQLite.
- `refresh-restaurants` runs the snapshot and then exports the filtered JSON/text files for bot use.
- `diagnose-refresh` reports the latest run counts plus export/filter exclusions for the current delivery context.
- `send-test-message` posts a one-off Slack verification message to the configured channel.

All commands accept `--config`, and the catalog-related commands also accept `--address`, `--lat`, `--lon`, and `--radius-miles` overrides. Use `--log-level DEBUG` when tuning discovery/parser behavior.

For bounded verification runs, `build-catalog` and `refresh-restaurants` also support:

- `--max-discovery-pages`
- `--max-store-pages`
- `--concurrent-store-pages`

`refresh-restaurants` also supports `--refreshed-at` so the exported `data/restaurants.json` and `data/restaurants_latest.txt` can carry an explicit ISO-8601 timestamp instead of the wall-clock completion time.

## Slack App Setup

Create a Slack app with:

- Socket Mode enabled
- app-level token with `connections:write`

Subscribe to bot events:

- `app_mention`

Bot token scopes:

- `app_mentions:read`
- `chat:write`
- `channels:history`
- `groups:history` if the destination channel is private

## Notes

- The DoorDash catalog path is intentionally browser-based because plain HTTP requests are currently brittle against DoorDash’s public defenses.
- Individual discovery/store page failures are logged and skipped so one bad page does not abort the whole monthly run.
- `data/manual_overrides.json` can still correct or supplement exported restaurants without changing scraper code.
- The refresh step also caches Google Maps rating lookups; restaurants with a confirmed Google Maps rating below `filters.minimum_google_maps_rating` are excluded, while places without a found rating stay eligible.
- Export changelogs are no longer recorded. When `refresh.archive_text_exports` is enabled, dated text exports older than 30 days are automatically deleted.
- Weekly Slack polls post three restaurants, accept `:one:`, `:two:`, and `:three:` votes during the poll window, and randomly break ties between the top options.
- `data/favorites.json` stores the favourites list that users build by mentioning the bot with a restaurant name.

## Running Detached

If you start the bot directly from an SSH shell, it normally stops when that shell disconnects. On this machine the robust path is a `systemd --user` service, not a foreground SSH session.

Files included for that setup:

- `scripts/run_foodbot.sh`
- `deploy/systemd/foodbot.service`

Recommended install flow:

```bash
mkdir -p ~/.config/systemd/user ~/.config/foodbot
cp deploy/systemd/foodbot.service ~/.config/systemd/user/foodbot.service
chmod +x scripts/run_foodbot.sh
cat > ~/.config/foodbot/foodbot.env <<'EOF'
SLACK_BOT_TOKEN=...
SLACK_APP_TOKEN=...
EOF
chmod 600 ~/.config/foodbot/foodbot.env
systemctl --user daemon-reload
systemctl --user enable --now foodbot.service
systemctl --user status foodbot.service
```

To keep the service running even after your last login session ends, enable lingering for your user:

```bash
sudo loginctl enable-linger "$USER"
```
