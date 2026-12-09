"""Shared wiring for the ported ravenhelper-bot cog tests.

Builds a real ``EventManager`` with the bot's `!` dispatcher and the helper's
`?` dispatcher, registers the cog under test, and captures what it sends. The
RavenNest client is a stand-in: nothing here touches the network.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest import mock

import ravenpy

from bot.commands.cog import Cog
from bot.commands.dispatchers import CommandDispatcher
from bot.commands.enums import Dispatcher, EventSource, UserRole
from bot.commands.event_manager import EventManager
from bot.commands.events import TwitchMessageEvent
from bot.commands.global_context import GlobalContext
from tests.async_case import AsyncTestCase


def iso(dt: datetime) -> str:
    """A RavenNest-style ISO timestamp, in UTC."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FakeRavenNest:
    """The RavenNest client calls the ported cogs make."""

    def __init__(self):
        now = datetime.now(timezone.utc)
        self.mult = ravenpy.ExpMult(
            startTime=iso(now - timedelta(hours=1)),
            endTime=iso(now + timedelta(hours=1)),
            multiplier=2.0,
            eventName="Double EXP",
        )
        self.market: tuple = ()
        self.vendor: list = []
        self.vendor_requests = 0
        self.characters: dict = {}
        self.refresh_count = 0
        self.mult_requests = 0

    async def get_global_mult(self):
        return self.mult

    async def _exp_multiplier(self):
        self.mult_requests += 1
        return {}

    async def refresh_items(self):
        self.refresh_count += 1

    async def get_marketplace(self):
        return self.market

    async def get_vendor_stock(self):
        self.vendor_requests += 1
        return self.vendor

    async def get_character_from_id(self, char_id):
        return self.characters.get(char_id)


class FakeCharacter:
    """The bits of ``ravenpy.Character`` a seller line uses."""

    def __init__(self, char_id: str, user_name: str, identifier: str):
        self.char_id = char_id
        self.user_name = user_name
        self.identifier = identifier


class FakeListing:
    """The bits of ``ravenpy.MarketplaceItem`` the market commands read."""

    def __init__(
        self,
        item: ravenpy.Item,
        *,
        seller_char_id: str = "char-1",
        amount: int = 1,
        price_per_item: int = 1000,
        created: datetime | None = None,
    ):
        self.item = item
        self.seller_char_id = seller_char_id
        self.amount = amount
        self.price_per_item = price_per_item
        self.created = created or datetime.now(timezone.utc)


class HelperCogCase(AsyncTestCase):
    """A case with `!` and `?` dispatchers and the cog classes it lists."""

    cog_classes: tuple[type[Cog], ...] = ()

    async def asyncSetUp(self):
        self.rf = FakeRavenNest()
        self.global_ctx = GlobalContext()
        self.global_ctx.ravennest = self.rf
        self.event_manager = EventManager(self.global_ctx)
        self.event_manager.add_dispatcher(
            CommandDispatcher(prefix="!", dispatcher_id=Dispatcher.Command)
        )
        self.event_manager.add_dispatcher(
            CommandDispatcher(prefix="?", dispatcher_id=Dispatcher.HelperCommand)
        )
        for cog_cls in self.cog_classes:
            await self.event_manager.add_cog(cog_cls)
        self.twitch_chat = mock.AsyncMock()

    async def asyncTearDown(self):
        for cog_cls in self.cog_classes:
            if cog_cls.__name__ in self.event_manager.cogs:
                await self.event_manager.remove_cog(cog_cls)

    async def dispatch(
        self,
        text: str,
        *,
        user: str = "viewer",
        user_id: str = "1001",
        roles: set[UserRole] | None = None,
    ) -> list[str]:
        """Send one chat message and return what the bot posted, in order."""
        event = TwitchMessageEvent(
            platform=EventSource.Twitch,
            data=mock.Mock(),
            text=text,
            id="msg-1",
            author_login=user,
            author_name=user,
            author_id=user_id,
            author_roles=set(roles) if roles else {UserRole.USER},
            room_name="town1",
            room_id="2002",
            bot_user_login="bot",
            bot_user_name="bot",
            bot_user_id="3003",
            bot_twitch=mock.Mock(),
            channel_twitch=None,
            twitch_chat=self.twitch_chat,
        )
        self.twitch_chat.send_message.reset_mock()
        await self.event_manager.process_event(event)
        return [call.args[1] for call in self.twitch_chat.send_message.call_args_list]

    async def dispatch_joined(self, text: str, **kwargs) -> str:
        """Everything one message posted, joined with spaces."""
        return " ".join(await self.dispatch(text, **kwargs))
