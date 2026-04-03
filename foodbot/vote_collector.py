from __future__ import annotations

from datetime import datetime

from foodbot.config import AppConfig
from foodbot.models import ActiveCycle, VoteSnapshot
from foodbot.slack_gateway import SlackGateway


class VoteCollector:
    def __init__(self, config: AppConfig, slack: SlackGateway) -> None:
        self.config = config
        self.slack = slack

    def collect(self, cycle: ActiveCycle, snapshot_at: datetime) -> VoteSnapshot:
        if not cycle.final_message_ts or not cycle.final_restaurant_id or not cycle.final_restaurant_name:
            raise ValueError("Cannot collect votes before the cycle has been finalized.")

        reactions = self.slack.fetch_message_reactions(cycle.channel_id, cycle.final_message_ts)
        thumbs_up = sorted(reactions.get(self.config.slack.positive_vote_emoji, set()))
        thumbs_down = sorted(reactions.get(self.config.slack.negative_vote_emoji, set()))

        return VoteSnapshot(
            cycle_id=cycle.cycle_id,
            restaurant_id=cycle.final_restaurant_id,
            restaurant_name=cycle.final_restaurant_name,
            snapshot_at=snapshot_at,
            channel_id=cycle.channel_id,
            message_ts=cycle.final_message_ts,
            thumbs_up_user_ids=thumbs_up,
            thumbs_down_user_ids=thumbs_down,
        )
