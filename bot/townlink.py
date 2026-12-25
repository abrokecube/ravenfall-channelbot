"""A town's two ends, the game and RavenBot, as the middleman sees them.

The rest of the bot says "the game" and "RavenBot"; only this module knows which
of them is the middleman's client and which its server:

- Local RavenBot (`"ravenbot": "local"`): our RavenBot connects to the middleman,
  which connects to the game. CLIENT is RavenBot, SERVER the game.
- Hosted RavenBot (`"hosted"`): the game connects to the middleman, which connects
  to the official bot (ravenbot.ravenfall.stream). CLIENT is the game, SERVER RavenBot.

On a hosted town nothing the bot injects may be answered at the official bot,
which never asked: the middleman drops those replies (`dropReplies`) or hands them
to the bot alone (`/api/send-to-client-and-wait-response`). Both need a middleman
build that has them.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from enum import Enum
from uuid import uuid4

from . import middleman
from .config import HOSTED, KICK, LOCAL, TWITCH, ChannelConfig
from .identity import kick_id_of

logger = logging.getLogger(__name__)

NO_ID = "00000000-0000-0000-0000-000000000000"
# What keeps the connection alive. They must reach the other end at once and
# unchanged: the game sends `session` only right after it connects, and a hosted
# bot that misses it doesn't know the town.
CONNECTION_IDENTIFIERS = frozenset(("session", "ping", "pong"))
# A sender with the bot's own id for a Kick user (bot/identity.py), which nobody else knows
_NEGATIVE_ID = re.compile(r'"PlatformId"\s*:\s*"?-')


class Origin(Enum):
    """Where a message the middleman shows the bot came from."""

    GAME = "game"
    RAVENBOT = "ravenbot"
    # Sent by this bot (or another API user), on its way to the game or to RavenBot
    API_TO_GAME = "api-to-game"
    API_TO_RAVENBOT = "api-to-ravenbot"


# By the message's source. "api-client" is a message to the server, as if the
# client had sent it, and "api-server" one to the client.
_LOCAL_ORIGINS = {
    "client": Origin.RAVENBOT,
    "server": Origin.GAME,
    "api-client": Origin.API_TO_GAME,
    "api-server": Origin.API_TO_RAVENBOT,
}
_HOSTED_ORIGINS = {
    "client": Origin.GAME,
    "server": Origin.RAVENBOT,
    "api-client": Origin.API_TO_RAVENBOT,
    "api-server": Origin.API_TO_GAME,
}


@dataclass(frozen=True)
class TownLink:
    connection_id: str
    ravenbot: str = LOCAL
    platforms: tuple[str, ...] = (TWITCH,)
    middleman_url: str = ""  # "" for the bot's own MIDDLEMAN_URL

    @classmethod
    def from_config(cls, config: ChannelConfig) -> TownLink:
        return cls(config.middleman_connection_id, config.ravenbot, config.platforms, config.middleman_url)

    @property
    def hosted(self) -> bool:
        """Whether the town uses the official hosted RavenBot, which this bot can't start, stop or watch."""
        return self.ravenbot == HOSTED

    @property
    def on_twitch(self) -> bool:
        return TWITCH in self.platforms

    @property
    def on_kick(self) -> bool:
        return KICK in self.platforms

    @property
    def _where(self) -> dict[str, str]:
        return {"api_url": self.middleman_url} if self.middleman_url else {}

    def origin(self, source: str) -> Origin | None:
        """Where a message with this middleman `source` came from, None for an unknown source."""
        return (_HOSTED_ORIGINS if self.hosted else _LOCAL_ORIGINS).get(source.lower())

    # --- sending ---

    async def send_to_game(self, message: str) -> dict:
        """Send a command to the game. Its reply goes to a local RavenBot, which posts it, and nowhere on a hosted town."""
        return await self._to_game(self.for_game(message))

    async def send_join(self, message: str) -> dict:
        """Send a `join` whose sender keeps its platform id, also on a town of another platform.

        The game ignores a join without one, and RavenNest finds the account by it. Only
        for the owner's helpers (bot/helpers/actions.py), whose Twitch ids and names are
        known: an unknown id creates an account, and another name renames the character.
        The player stays a Twitch one in the game, so the hosted bot doesn't post its
        replies on Kick. `for_game`'s senders still find it by name.

        Raises:
            ValueError: The message isn't a join, or its sender has no platform id.
        """
        data = json.loads(message)
        sender = data.get("Sender") or {}
        if data.get("Identifier") != "join" or not (sender.get("Platform") and sender.get("PlatformId")):
            raise ValueError("Only a join with a platform id may keep its sender")
        if kick_id_of(sender["PlatformId"]) is not None:
            raise ValueError("RavenNest would make an account for an id only this bot knows")
        if not data.get("CorrelationId"):
            data["CorrelationId"] = str(uuid4())
        return await self._to_game(json.dumps(data))

    async def _to_game(self, message: str) -> dict:
        if self.hosted:
            return await middleman.send_to_client(self.connection_id, message, drop_replies=True, **self._where)
        return await middleman.send_to_server(self.connection_id, message, **self._where)

    async def send_to_game_and_wait(self, message: str, timeout: int = 30) -> middleman.SendAndWaitResult:
        """Send a command to the game and return its reply, which RavenBot doesn't get."""
        message = self.for_game(message)
        send = middleman.send_to_client_and_wait_response if self.hosted else middleman.send_to_server_and_wait_response
        return await send(self.connection_id, message, timeout=timeout, **self._where)

    async def send_to_ravenbot(self, message: str) -> dict:
        """Send RavenBot a message as the game, which it posts in chat."""
        if self.hosted:
            return await middleman.send_to_server(self.connection_id, message, **self._where)
        return await middleman.send_to_client(self.connection_id, message, **self._where)

    def for_game(self, message: str) -> str:
        """`message` as this town's game may have it.

        The game copies a sender's platform and platform id onto the player it finds.
        The bot's stored senders are Twitch ones, and one of those would make a
        player of a Kick town a Twitch user, whom the hosted bot then doesn't answer.
        So a sender from a platform the town isn't on loses its ids, and the game
        finds the player by name.

        A negative id is the bot's own for a Kick user (bot/identity.py): a Kick town gets
        the Kick id in it, and no town ever the id itself.
        """
        if self.on_twitch and not self.hosted and not _NEGATIVE_ID.search(message):
            return message
        data = json.loads(message)
        # The middleman tells the replies by it, and the game ignores a repeated one
        if not data.get("CorrelationId"):
            data["CorrelationId"] = str(uuid4())
        sender = data.get("Sender")
        kick = kick_id_of(sender.get("PlatformId")) if sender else None
        if kick is not None:
            sender = data["Sender"] = {**sender, "Platform": KICK, "PlatformId": str(kick)}
        if sender and (sender.get("Platform") or "").lower() not in self.platforms:
            data["Sender"] = {**sender, "Id": NO_ID, "CharacterId": NO_ID, "Platform": None, "PlatformId": None}
        return json.dumps(data)

    # --- the connection ---

    async def status(self) -> tuple[middleman.ConnectionStatus | None, str | None]:
        return await middleman.get_connection_status(self.connection_id, **self._where)

    def game_connected(self, status: middleman.ConnectionStatus) -> bool:
        return status.client_connected if self.hosted else status.server_connected

    async def ensure_connected(self, timeout: int = 0) -> None:
        """Have the middleman connect to the game, if it lets idle connections close.

        Nothing to do on a hosted town: the game makes that connection, and the
        middleman keeps it open.
        """
        if not self.hosted:
            await middleman.ensure_connected(self.connection_id, timeout, **self._where)

    async def reconnect(self, timeout: int = 0) -> dict:
        """Point the middleman at a restarted game.

        Not on a hosted town: the new game has connected by itself and said which
        town it is, and a reconnect would cut off that new connection.
        """
        if self.hosted:
            return {"success": True}
        return await middleman.force_reconnect(self.connection_id, timeout, **self._where)
