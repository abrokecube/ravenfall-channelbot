"""Which of a town's players a chatter is.

On Twitch a chatter's login is their name in the game. On Kick it isn't: the game shows the name of
the Ravenfall account, and the player with a Kick chatter's name can be somebody else. There the
player is found by the characters RavenNest says are theirs (bot/identity.py), and never by name.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from bot.commands.bans import find_user
from bot.commands.exceptions import CommandError
from bot.config import KICK, TWITCH
from bot.identity import kick_id_of
from bot.message_builders import SenderBuilder
from database.models import Character
from database.session import get_async_session
from database.utils import get_formatted_sender_data, get_kick_sender_by_id

if TYPE_CHECKING:
    from bot.commands.global_context import GlobalContext
    from bot.models import Player
    from bot.ravenfallchannel import RFChannel


async def player_of(channel: RFChannel, user_id: str | int, login: str, platform: str, **freshness) -> Player | None:
    """The chatter's player in the town, {} if they aren't playing there, None if the query failed.

    Use the player's `name` for anything sent to the game. A Kick player who just joined isn't
    found until RavenNest has said whose character it is, usually some seconds.

    Args:
        channel: The town.
        user_id: The bot's own id for the chatter (`MessageEvent.author_id`), not a Kick id.
        login: Their login on `platform`.
        platform: KICK or TWITCH (`chat_platform(event)`).
        freshness: `RFChannel.get_query`'s.
    """
    if platform != KICK:
        return await channel.get_player(login, **freshness)
    players = await channel.get_players(**freshness)
    if players is None:
        return None
    return (await players_of(players, [user_id])).get(str(user_id), {})


async def character_owners(char_ids: Iterable[str]) -> dict[str, str]:
    """The user id each of these characters belongs to, for those whose owner is known. Ids in lowercase."""
    wanted = {str(c).lower() for c in char_ids if c}
    if not wanted:
        return {}
    async with get_async_session() as session:
        found = await session.execute(
            select(Character.id, Character.twitch_id).where(
                Character.id.in_(wanted | {c.upper() for c in wanted}), Character.twitch_id.is_not(None),
            )
        )
        return {str(char_id).lower(): str(user_id) for char_id, user_id in found.all()}


async def players_of(players: Iterable[Player], user_ids: Iterable[str | int]) -> dict[str, Player]:
    """Which of these users play here, by user id, going by whose the characters are."""
    wanted = {str(u) for u in user_ids}
    players = [p for p in players if p.get("id")]
    owners = await character_owners(p["id"] for p in players)
    found: dict[str, Player] = {}
    for player in players:
        owner = owners.get(str(player["id"]).lower())
        if owner in wanted:
            found.setdefault(owner, player)
    return found


# --- [ sending the chatter's player something ] --------------------------------

class NotPlaying(CommandError):
    """The chatter's player can't be named to the game. The message says why, for chat."""


@dataclass(frozen=True)
class GamePlayer:
    """The chatter in a town's game."""

    name: str  # what the game knows them by, also for a gift
    char_id: str | None = None  # None when they're only known by name, as in a Twitch town
    # Speaks to the game for exactly this character. None: use what the town has for the name
    sender: dict[str, Any] | None = None


def by_character(channel: RFChannel, platform: str) -> bool:
    """Whether a chatter's player has to be found by their characters: they are on Kick, or the
    town is, where a player with a Twitch chatter's name can be somebody else."""
    return platform == KICK or getattr(channel, "on_kick", False) is True


async def game_player(
    channel: RFChannel, user_id: str | int, login: str, platform: str, **freshness,
) -> GamePlayer:
    """Who to name to the game for a chatter: whom items and coins go to, and whose are counted.

    In a Twitch town a Twitch chatter is their login, without asking the game. Everybody else is
    looked up by `player_of`'s rules.

    Raises:
        NotPlaying: They aren't in the town, or it can't be told which player they are.
    """
    if not by_character(channel, platform):
        return GamePlayer(login)
    players = await channel.get_players(**freshness)
    if players is None:
        raise NotPlaying("The game isn't answering right now. Try again in a minute.")
    player = (await players_of(players, [user_id])).get(str(user_id))
    if player is None:
        raise NotPlaying(await _why_not_found(channel, players))
    if not only_one_named(players, player["name"]):
        # A gift goes to a name, and the game would pick one of them
        raise NotPlaying(f"Two players here are called {player['name']}, so I can't tell the game which one you are.")
    return GamePlayer(player["name"], str(player["id"]).lower(), await sender_for(channel, player, user_id))


async def named_player(g_ctx: GlobalContext, channel: RFChannel, name: str, platform: str) -> GamePlayer:
    """Who to name to the game for somebody named in chat (`AccountName`), as `game_player` does for a chatter.

    Raises:
        CommandError: They aren't in the town, or it isn't known who that is.
    """
    if ":" not in name and not by_character(channel, platform):
        return GamePlayer(name)
    user = await find_user(g_ctx, name, prefer=platform)
    if not by_character(channel, user.platform):
        return GamePlayer(user.login)
    if user.user_id is None:
        raise CommandError(f"I don't know who {user.name} is: I haven't seen them in chat yet")
    try:
        return await game_player(channel, user.user_id, user.login, user.platform)
    except NotPlaying as e:
        raise CommandError(f"Couldn't tell which player in {channel.channel_name}'s town is {user.name}") from e


def only_one_named(players: Iterable[Player], name: str) -> bool:
    return sum(str(p.get("name") or "").casefold() == name.casefold() for p in players) == 1


async def _why_not_found(channel: RFChannel, players: list[Player]) -> str:
    here = {str(p["id"]).lower() for p in players if p.get("id")}
    unknown = here - set(await character_owners(here))
    identities = getattr(channel, "identities", None)
    if unknown and identities is not None:
        identities.note_characters(unknown)
        return (f"I don't see you in {channel.channel_name}'s town yet. If you just joined, try again in a "
                "minute: I first have to ask Ravenfall whose character it is.")
    return f"You are not in the game in {channel.channel_name}'s town. Join it first, then try again."


async def sender_for(channel: RFChannel, player: Player, user_id: str | int | None = None) -> dict[str, Any]:
    """A sender the game takes for exactly this player, with the badges they last had here.

    The game looks for the character's id first. It then copies the sender's platform id onto the
    player, so only a proven one goes in it.

    Args:
        user_id: Whose character it is. Looked up when it isn't given.
    """
    char_id, name = str(player["id"]).lower(), player["name"]
    if user_id is None:
        user_id = (await character_owners([char_id])).get(char_id)
    platform = platform_id = None
    seen: dict[str, Any] | None = None
    if user_id is not None:
        identities = getattr(channel, "identities", None)
        kick = kick_id_of(user_id) or (identities.kick_id_for(user_id) if identities is not None else None)
        async with get_async_session() as session:
            if channel.on_kick and kick is not None:
                platform, platform_id = KICK, str(kick)
                seen = await get_kick_sender_by_id(session, channel.channel_id, platform_id)
            elif channel.on_twitch and int(user_id) > 0:
                platform, platform_id = TWITCH, str(user_id)
                seen = await get_formatted_sender_data(session, channel.channel_id, name.lower())
                if str(seen.get("PlatformId")) != platform_id:
                    seen = None  # somebody else's name now
    sender = SenderBuilder(username=name, character_id=char_id, platform=platform, platform_id=platform_id).build()
    if seen:
        for key in ("DisplayName", "Color", "IsSubscriber", "IsVip", "SubTier", "Identifier"):
            sender[key] = seen[key]
    return sender
