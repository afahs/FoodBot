from __future__ import annotations

from slack_sdk import WebClient


class SlackGateway:
    def __init__(self, bot_token: str) -> None:
        if not bot_token:
            raise ValueError("SLACK_BOT_TOKEN is required to run the bot.")
        self.client = WebClient(token=bot_token)

    def post_message(self, channel_id: str, text: str, thread_ts: str | None = None) -> str:
        payload = {"channel": channel_id, "text": text}
        if thread_ts is not None:
            payload["thread_ts"] = thread_ts
        response = self.client.chat_postMessage(**payload)
        return response["ts"]

    def fetch_message_reactions(self, channel_id: str, message_ts: str) -> dict[str, set[str]]:
        response = self.client.conversations_history(
            channel=channel_id,
            latest=message_ts,
            inclusive=True,
            limit=1,
        )
        messages = response.get("messages", [])
        if not messages:
            return {}
        reactions = messages[0].get("reactions", [])
        return {
            reaction["name"]: set(reaction.get("users", []))
            for reaction in reactions
            if reaction.get("name")
        }

    def reaction_users(self, channel_id: str, message_ts: str, reaction_name: str) -> set[str]:
        reactions = self.fetch_message_reactions(channel_id, message_ts)
        return reactions.get(reaction_name, set())
