"""Low-level game I/O helpers, response types, and item-send exceptions.

Talks to Ravenfall through the middleman, waits for unprompted game messages,
formats sender payloads, and waits out dungeon preparation.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from bot.messageprocessor import RavenfallMessage
from bot.models import RFChannelSubEvent
from database.session import get_async_session
from database.utils import get_formatted_sender_data

if TYPE_CHECKING:
    from bot.ravenfallchannel import RFChannel


logger = logging.getLogger(__name__)

# How long a gift waits for the game to finish preparing a dungeon
DUNGEON_PREP_MAX_WAIT = 300
NO_SENDER_ID = "00000000-0000-0000-0000-000000000000"


@dataclass
class RavenfallResponse:
    response: RavenfallMessage
    response_id: str
    formatted_response: str


class BaseItemSendException(Exception):
    def __init__(self, message: str, items_sent: int = 0):
        super().__init__(message)
        self.message = message
        self.items_sent = items_sent


class CouldNotSendMessageError(BaseItemSendException):
    pass


class CouldNotSendItemsError(BaseItemSendException):
    pass


class GameTimeoutError(BaseItemSendException):
    pass


class OutOfItemsError(BaseItemSendException):
    pass


class PartialSendError(BaseItemSendException):
    pass


class ItemNotFoundError(BaseItemSendException):
    pass


class RecipientNotFoundError(BaseItemSendException):
    pass


class UnconfirmedSendError(BaseItemSendException):
    """A gift got no reply and checking the recipient's inventory could not settle whether it arrived.

    `items_sent` is what was confirmed before it. `unconfirmed` items may or may not
    have arrived, so they must be neither resent nor refunded automatically.
    `recipient_absent` means the recipient left, so their count can be checked when
    they return, against `baseline`.
    """
    def __init__(self, message: str, items_sent: int = 0, unconfirmed: int = 0,
                 baseline: int | None = None, recipient_absent: bool = False):
        super().__init__(message, items_sent)
        self.unconfirmed = unconfirmed
        self.baseline = baseline
        self.recipient_absent = recipient_absent


async def get_sender_str(channel: RFChannel, sender_username: str, safe: bool = False):
    """Return formatted sender data for `sender_username` in `channel`.

    With `safe=True`, elevated role flags (`IsBroadcaster`, `IsModerator`,
    `IsGameAdministrator`, `IsGameModerator`) are forced to False.
    """
    async with get_async_session() as session:
        sender = await get_formatted_sender_data(session, channel.channel_id, sender_username)
    if safe:
        sender = {
            **sender,
            "IsBroadcaster": False,
            "IsModerator": False,
            "IsGameAdministrator": False,
            "IsGameModerator": False,
        }
    return sender


async def send_ravenfall(channel: RFChannel, message: str, timeout: int = 15, forward: bool = True):
    """Send a command to Ravenfall and return a parsed RavenfallResponse.

    With `forward` the game's reply is passed on to RavenBot, which posts it in
    chat. Turn it off for checks the user doesn't need to see. The hosted RavenBot
    didn't see the command and is never sent one, so there the bot posts it.

    Raises:
        CouldNotSendMessageError: If communication failed.
        GameTimeoutError: If no response was received within `timeout` seconds.
    """
    response = await channel.link.send_to_game_and_wait(message, timeout=timeout)
    if not response.get("success", False):
        logger.error(f"Could not talk to Ravenfall: {response}")
        raise CouldNotSendMessageError("Could not talk to Ravenfall")
    if response["timeout"]:
        raise GameTimeoutError("Timed out waiting for response")
    response_dict = response["responses"][0]

    match = channel.rfloc.identify_string(response_dict['Format'])
    formatted_response = channel.rfloc.translate_string(response_dict['Format'], response_dict['Args'], match).strip()
    edited_response = response_dict.copy()
    edited_response["CorrelationId"] = None
    edited_response["Format"] = formatted_response
    edited_response["Args"] = []
    if forward and channel.link.hosted:
        await channel.say_game_answer(response_dict, formatted_response)
    elif forward:
        await channel.link.send_to_ravenbot(json.dumps(edited_response))

    response_id = None
    if match is not None:
        response_id = match.key
    return RavenfallResponse(
        response = response_dict,
        response_id = response_id,
        formatted_response = formatted_response
    )


async def wait_for_message(channel: RFChannel, check, timeout: int = 15):
    """Wait for a Ravenfall message matching `check` and return a RavenfallResponse.

    Raises:
        GameTimeoutError: If waiting times out.
    """
    response = await channel.ravenfall_waiter.wait_for_message(check, timeout=timeout)
    if response is None:
        raise GameTimeoutError("Timed out waiting for response")
    response_dict = response
    match = channel.rfloc.identify_string(response_dict['Format'])
    formatted_response = channel.rfloc.translate_string(response_dict['Format'], response_dict['Args'], match).strip()
    edited_response = response_dict.copy()
    edited_response["CorrelationId"] = None
    edited_response["Format"] = formatted_response
    edited_response["Args"] = []

    response_id = None
    if match is not None:
        response_id = match.key
    return RavenfallResponse(
        response = response_dict,
        response_id = response_id,
        formatted_response = formatted_response
    )


async def wait_while_dungeon_prepares(channel: RFChannel, on_wait=None, max_wait: float = DUNGEON_PREP_MAX_WAIT) -> bool:
    """Wait until the game has finished preparing a dungeon.

    The game doesn't answer commands while it prepares one, so a gift sent then
    times out. `on_wait` is awaited once if there is anything to wait for.
    Returns whether it waited.

    Raises:
        GameTimeoutError: If the dungeon is still being prepared after `max_wait` seconds.
    """
    if channel.sub_event != RFChannelSubEvent.DUNGEON_PREPARE:
        return False
    logger.info(f"Waiting for {channel.channel_name} to finish preparing a dungeon before gifting")
    if on_wait is not None:
        try:
            await on_wait()
        except Exception:
            logger.warning("Could not say that the gift is waiting for the dungeon", exc_info=True)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    while channel.sub_event == RFChannelSubEvent.DUNGEON_PREPARE:
        if loop.time() >= deadline:
            raise GameTimeoutError("The game is still preparing a dungeon")
        await asyncio.sleep(1)
    return True
