"""Redeem-related utilities and Twitch reward handlers.

Helpers for sending items/coins to players and Twitch redemption handlers
integrated with Ravenfall.
"""

from bot.ravenfallchannel import RFChannel

from ..commands.cog import Cog
from ..commands.events import MessageEvent
from ..commands.events import CommandEvent, KickRedemptionEvent, TwitchRedemptionEvent
from ..commands.decorators import command, checks, parameter, on_twitch_redeem
from ..commands.cooldown import Cooldown
from ..commands.enums import BucketType, UserRole
from ..commands.checks import ChatOnly, MinPermissionLevel
from ..commands.converters import AccountName, RangeInt, Choice, RFChannelConverter, RFItemConverter
from ..commands.exceptions import CommandError

# from ..commands import CommandEvent, Commands, TwitchRedemptionEvent, CommandEvent, checks, parameter, cooldown, Cooldown
# from ..command_enums import UserRole, Platform, CustomRewardRedemptionStatus, BucketType
# from ..command_utils import HasRole, TwitchOnly, RangeInt, Choice
# from ..command_exceptions import CommandError
# from ..commands_old.cog import Cog
# from utils.commands_rf import RFChannelConverter, TwitchUsername, RFItemConverter

from ..ravenfallmanager import RFChannelManager
from ..ravenfallloc import pl
from ..exceptions import OutOfStockError
from ..helpers.registry import StockUnknown
from ..models import ScrollType, RFChannelEvent
from bot import sitepush
from bot.config import get_settings
from bot.itemref import GROUPS, item_group
from bot.viewerlookup import key_secret, sign_viewer_key
from bot.gameio import (
    BaseItemSendException,
    CouldNotSendItemsError,
    CouldNotSendMessageError,
    GameTimeoutError,
    ItemNotFoundError,
    OutOfItemsError,
    PartialSendError,
    RecipientNotFoundError,
)
from bot.gifting import (
    NOT_ALL_COUNTED,
    get_all_item_count,
    get_coins_count,
    get_item_count,
    send_coins,
    send_items,
)
from database.session import get_async_session
from database.utils import add_credits, get_user_credits, get_channel
import logging
import json
from typing import Awaitable, List
from ravenpy import ravenpy
from ravenpy.ravenpy import Item
import os
import asyncio
from utils.utils import upload_to_bin
from bot.ravenfallrestarttask import RestartReason
import re
from urllib.parse import urlencode
from utils.routines import routine
from datetime import timedelta, datetime, timezone
from bot.models import Player
from bot.chatplayer import GamePlayer, game_player, named_player
from bot.commands.bans import find_user, lookup_twitch_id
from bot.config import TWITCH
from bot.creditlocks import credit_locks
from bot.identity import chat_platform, is_kick_only
from database.identity import twitch_ids_by_name
from database.models import UserCreditIdleEarn, Character, Channel, User
from sqlalchemy import select


logger = logging.getLogger(__name__)

RAID_SCROLL_SIZE = 2
DUNGEON_SCROLL_SIZE = 8
MAX_QUEUE_SIZE = 20
NON_MOD_MAX_BATCH_SCROLLS = 99

assert DUNGEON_SCROLL_SIZE <= NON_MOD_MAX_BATCH_SCROLLS, "Non-mods won't be able to queue dungeon scrolls!"
assert RAID_SCROLL_SIZE <= NON_MOD_MAX_BATCH_SCROLLS, "Non-mods won't be able to queue raid scrolls!"

def fill_whitespace(text: str, pattern: str = ". "):
    """
    Replace whitespace runs with a repeated pattern, keeping a single real space
    at each edge of the run. The total length of the run is preserved.

    Example:
        "a          b" -> "a . . . .  b"
    """
    def repl(m):
        run = m.group(0)
        run_len = len(run)
        if run_len <= 2:
            # Too short to fit pattern inside — leave as-is
            return run

        # Keep 1 space at each end
        inner_len = run_len - 2
        repeated = (pattern * ((inner_len // len(pattern)) + 1))[:inner_len]

        return " " + repeated + " "

    return re.sub(r' +', repl, text)


def stock_site_url(base: str, town: str, login: str | None = None, key: str | None = None) -> str | None:
    """The item page with `town`'s stock and only what's in stock, for `login`; None without a site.

    `key` (`bot.viewerlookup.sign_viewer_key`) lets the page show `login`'s credits.
    """
    if not base:
        return None
    query = {"town": town.lower()}
    if login:
        query["u"] = login.lower()
        if key:
            query["k"] = key
    return f"{base}/items?{urlencode(query)}"


class RedeemRFCog(Cog):
    """Cog handling Twitch reward redemptions and item/coin distribution.

    Manages stock queries and redeem handlers that give coins, items or credits.
    """

    help_doc = f"""
    **Item Credits**

    - Earn credits passively by playing in a town, or through Channel Point redeems (*Get N item credits* and *lurking*).
    - Check your balance with `!credits balance`, look up an item's price with `!credits value <item>`, and buy items from town stock with `!credits buy <item> [count]`.
    - Credits are only deducted after the in-game gift succeeds. If a bulk order can only be partially delivered, you are charged only for the items actually sent. Soulbound and 0-credit items cannot be redeemed.

    **Stock**

    - `!stock <item>` and `!stock coins` count the combined sendable inventory across the town's stock characters.
    - `!stock all` links the item page on the bot's site: every item with its stats and price, and the town's live stock. `!stock all --paste` uploads a text list of the stock and prices instead.

    **Scroll Queue**

    - Queue dungeon or raid scrolls with `!queuescroll <dungeon|raid> [count]` (alias `!qs`) or via Channel Point redeems.
    - **Cost:** 25 item credits per queued scroll. The first scroll queued when the queue is empty and no event is running is free.
    - **Limits:** Queue capacity is {MAX_QUEUE_SIZE} units ({RAID_SCROLL_SIZE} units per raid scroll, {DUNGEON_SCROLL_SIZE} units per dungeon scroll), capped by the town's available scroll stock.
    - **Execution:** Scrolls fire automatically one by one when no event, restart, or shutdown is active. If stock runs out before a scroll fires, it is automatically refunded.
    - **Refunds:** `!qs refund` removes and refunds all credit-paid scrolls you have waiting in the queue (not the scroll currently firing, free scrolls, or Channel Point redeems).
    """
    def __init__(self, event_manager):
        super().__init__(event_manager)
        self.item_price_dict = {}
        item_values_path = get_settings().item_values_path
        if os.path.exists(item_values_path):
            item_price_json = json.load(open(item_values_path))
            self.item_price_dict = {item_name.lower(): price for item_name, price in item_price_json.items()}
        else:
            logger.error("item_values.json not found")
        self.idle_points.start()
        
        self.lurk_cd = Cooldown(1, 10, [BucketType.CHANNEL])

    @routine(delta=timedelta(seconds=15), wait_remainder=True, max_attempts=99999)
    async def idle_points(self):
        if not self.global_context.ravenfall_manager:
            return
        for ch in self.global_context.ravenfall_manager.channels:
            # PlayerFeed polls a watched town every 10 s: share its answer.
            chars: List[Player] | None = await ch.get_players(max_age=12.0)
            if not chars:
                continue

            now = datetime.now(timezone.utc)
            char_ids = [player.get("id") for player in chars if player.get("id")]
            if not char_ids:
                continue
            if ch.on_kick:
                # Twitch players' characters are known from their commands (`record_character_and_user`)
                self.global_context.ravenfall_manager.identities.note_characters(char_ids)

            async with get_async_session() as session:
                char_rows = await session.execute(
                    select(Character).where(Character.id.in_(char_ids))
                )
                characters = {char.id: char for char in char_rows.scalars()}

                idle_rows = await session.execute(
                    select(UserCreditIdleEarn).where(UserCreditIdleEarn.char_id.in_(char_ids))
                )
                channel_db = await get_channel(session, id=ch.channel_id, name=ch.channel_name)
                earn_rate = 3 if not channel_db else channel_db.idle_earn_rate

                idle_records = {rec.char_id: rec for rec in idle_rows.scalars()}

                present_ids = set()

                for player in chars:
                    char_id = player.get("id")
                    if not char_id:
                        continue
                    present_ids.add(char_id)

                    character = characters.get(char_id)
                    if character is None:
                        continue

                    record = idle_records.get(char_id)
                    if record is None:
                        record = UserCreditIdleEarn(
                            char_id=char_id,
                            total_time=0,
                            last_seen_timestamp=now,
                        )
                        session.add(record)
                        idle_records[char_id] = record
                        prev_total = 0.0
                        last_seen = None
                    else:
                        prev_total = float(record.total_time or 0)
                        last_seen: datetime = record.last_seen_timestamp
                        if last_seen is not None and last_seen.tzinfo is None:
                            last_seen = last_seen.replace(tzinfo=timezone.utc)

                    elapsed = 0.0
                    if last_seen is not None:
                        elapsed = (now - last_seen).total_seconds()
                        if elapsed < 0:
                            elapsed = 0.0
                        if elapsed > 40:  # treat as a fresh re-entry
                            elapsed = 0.0

                    record.total_time = prev_total + elapsed
                    record.last_seen_timestamp = now

                    interval_seconds = channel_db.idle_earn_interval

                    earned_chunks = (
                        int(record.total_time // interval_seconds)
                        - int(prev_total // interval_seconds)
                    )
                    if earned_chunks > 0 and character.twitch_id is not None:
                        credits = earned_chunks * earn_rate
                        await add_credits(
                            session,
                            character.twitch_id,
                            credits,
                            f"Idle town earnings ({character.id})",
                            record_transaction=False
                        )

    @staticmethod
    async def _read_stock[T](read: Awaitable[T]) -> T:
        """A stock count, or an error for the chatter if it isn't known."""
        try:
            return await read
        except StockUnknown as e:
            logger.warning(f"Couldn't read the stock: {e}")
            raise CommandError("Could not read the stock. Try again later.")

    async def send_coins_redeem(self, ctx: TwitchRedemptionEvent | KickRedemptionEvent, amount: int):
        """Handle a coin redemption and attempt to send `amount` coins to the redeemer."""
        channel = self.global_context.ravenfall_manager.get_channel(channel_id=ctx.room_id)
        if isinstance(ctx, KickRedemptionEvent):
            await self._send_coins_on_kick(ctx, channel, amount)
            return
        if channel is None:
            return
        # In a town that's on Kick too, a player with their name can be somebody else
        name = (await game_player(channel, ctx.author_id, ctx.author_login, TWITCH)).name
        await ctx.send(f"Sending {amount:,} coins to {name}...")
        try:
            await send_coins(
                name, channel, amount,
                on_busy=lambda: ctx.send("The game is preparing a dungeon. Your coins will be sent once it's ready."),
            )
        except OutOfItemsError as e:
            await ctx.cancel()
            logger.error(f"Error in coin redeem: {e}")
            await ctx.send(f"There are not enough coins in stock. You have been refunded.")
            return
        except RecipientNotFoundError as e:
            await ctx.cancel()
            logger.error(f"Error in command: {e}")
            await asyncio.sleep(0.5)
            await ctx.send(f"❌ Error: You are not in the game. You have been refunded.")
            return
        except (CouldNotSendMessageError, CouldNotSendItemsError, GameTimeoutError) as e:
            await ctx.cancel()
            logger.error(f"Error in coin redeem: {e}")
            await ctx.send(f"❌ Error: {e}. Please try again. You have been refunded.")
            return
        except PartialSendError as e:
            logger.error(f"Partial send error in coin redeem: {e}")
            await ctx.send(f"❌ {e}. pinging @{get_settings().owner_twitch_username}")
            return
        except Exception as e:
            await ctx.cancel()
            logger.error(f"Unknown error occurred in coin redeem", exc_info=True)
            await ctx.send(f"❌ An unknown error occurred. Please try again later. You have been refunded.")
            return
        await ctx.fulfill()

    async def _send_coins_on_kick(self, ctx: KickRedemptionEvent, channel: RFChannel | None, amount: int):
        """`send_coins_redeem` on Kick. The points only go back when no coins can have arrived.

        What it raises refunds them (`KickRedemptionEvent.failed`).
        """
        if channel is None:
            raise CommandError("This town isn't running")
        # While it's certain that nothing was sent: later a lost connection leaves that open
        if channel.is_restarting() or channel.link.hosted and not channel.link.game_connected(channel.middleman_connection_status):
            raise CommandError("The game isn't connected right now. Try again later")
        # Their Kick name isn't their name in the game, so this finds the player by whose character it is
        player = await game_player(channel, ctx.author_id, ctx.author_login, chat_platform(ctx))
        await ctx.send(f"Sending {amount:,} coins to {player.name}...")
        owner = f"@{get_settings().owner_twitch_username}"
        try:
            await send_coins(
                player.name, channel, amount,
                on_busy=lambda: ctx.send("The game is preparing a dungeon. Your coins will be sent once it's ready."),
            )
        except BaseItemSendException as e:
            logger.error(f"Error in coin redeem {ctx.id} of {ctx.author_login}: {e!r}, {e.items_sent:,} coins sent")
            if e.items_sent or isinstance(e, PartialSendError):
                await ctx.data.accept(f"only {e.items_sent:,} of {amount:,} coins were sent: {e}")
                await ctx.reply(
                    f"❌ You only got {e.items_sent:,} of your {amount:,} coins, so your points weren't refunded. "
                    f"{owner} can send the rest."
                )
            elif isinstance(e, OutOfItemsError):
                raise CommandError("There are not enough coins in stock")
            elif isinstance(e, RecipientNotFoundError):
                raise CommandError("You are not in the game")
            elif isinstance(e, CouldNotSendItemsError):  # the game said no
                raise CommandError(f"{e}. Please try again later")
            else:
                # No answer, or the connection broke, maybe after the game got it
                await self._leave_coins_open(ctx, owner, repr(e))
            return
        except Exception as e:
            logger.error(f"Unknown error in coin redeem {ctx.id} of {ctx.author_login}", exc_info=True)
            await self._leave_coins_open(ctx, owner, repr(e))
            return
        await ctx.fulfill()
        # On Twitch RavenBot posts the game's answer. The hosted one isn't given it
        await ctx.reply(f"{amount:,} coins have been sent to {player.name}.")

    @staticmethod
    async def _leave_coins_open(ctx: KickRedemptionEvent, owner: str, problem: str):
        """The game didn't answer. The coins may have arrived, so a refund could pay twice."""
        await ctx.leave_open(f"the coins may or may not have arrived: {problem}")
        await ctx.reply(
            f"❌ I can't tell if you got your coins. {owner} please check, and accept or reject the reward in "
            "Kick's reward queue."
        )
    
    # @Cog.redeem(name="Receive 25,000 coins")
    # async def coins_25_000(self, ctx: TwitchRedemptionEvent | KickRedemptionEvent):
    #     await self.send_coins_redeem(ctx, 25000)

    # @Cog.redeem(name="Receive 250,000 coins")
    # async def coins_250_000(self, ctx: TwitchRedemptionEvent | KickRedemptionEvent):
    #     await self.send_coins_redeem(ctx, 250000)

    # @Cog.redeem(name="Receive 1,000,000 coins")
    # async def coins_1_000_000(self, ctx: TwitchRedemptionEvent | KickRedemptionEvent):
    #     await self.send_coins_redeem(ctx, 1000000)
    @on_twitch_redeem(
        lambda e: re.match(r'^[Rr]eceive (?P<amount>[0-9,]+) coins?$', e.redeem_name), max_age=24 * 3600,
    )
    async def redeem_coins(self, ctx: TwitchRedemptionEvent | KickRedemptionEvent, result: re.Match):
        coins_str: str = result.group('amount').replace(',', '')
        coins = int(coins_str)
        await self.send_coins_redeem(ctx, coins)

    async def send_item_credits_redeem(self, ctx: TwitchRedemptionEvent | KickRedemptionEvent, amount: int, quiet: bool = False):
        """Credit `amount` item credits to the redeemer and optionally notify them."""
        if isinstance(ctx, KickRedemptionEvent):
            async with get_async_session() as session:
                # Together with the credits, so they're given once whatever happens
                await ctx.data.accept_in(session)
                trans_id = await add_credits(session, ctx.author_id, amount, "Item credits redeem")
            if not quiet:
                await ctx.reply(f"You have been given {amount:,} item credits. (ID: {trans_id})")
            return
        async with get_async_session() as session:
            trans_id = await add_credits(session, ctx.author_id, amount, "Item credits redeem")
            if not quiet:
                await ctx.send(f"You have been given {amount:,} item credits. (ID: {trans_id})")
        await ctx.fulfill()

    @on_twitch_redeem(lambda e: "lurking" in e.redeem_name.lower(), max_age=None, refund_after_crash=True)
    async def lurking(self, ctx: TwitchRedemptionEvent | KickRedemptionEvent, result: re.Match):
        if self.lurk_cd.get_retry_after(ctx) <= 0:
            await ctx.send("Thanks for lurking!")
            self.lurk_cd.update_rate_limit(ctx)
        await self.send_item_credits_redeem(ctx, ctx.redeem_cost, quiet=True)

    @on_twitch_redeem(
        lambda e: re.match(r'^[Gg]et (?P<amount>[0-9,]+) item credits?$', e.redeem_name),
        max_age=None, refund_after_crash=True,
    )
    async def redeem_credits(self, ctx: TwitchRedemptionEvent | KickRedemptionEvent, result: re.Match):
        credits_str: str = result.group('amount').replace(',', '')
        credits = int(credits_str)
        await self.send_item_credits_redeem(ctx, credits)

    @command(
        name="credits balance",
        aliases=[
            "credits bal",
            "credits b",
            "creditsbal",
            "creditsb",
            "credits",
            "credit bal",
            "credit b",
            "creditbal",
            "creditb",
            "credit",
        ]
    )
    @checks(ChatOnly)
    async def credits_balance(self, ctx: CommandEvent):
        """Check your current item credits balance."""
        async with get_async_session() as session:
            credits = await get_user_credits(session, ctx.message.author_id)
            await ctx.message.reply(f"You have {credits:,} item {pl(credits, 'credit', 'credits')}.")

    @command(
        name="credits value",
        aliases=[
            "credits val",
            "credits v",
            "creditsval",
            "creditsv",
            "credit value",
            "credit price",
            "credits price",
            "credit val",
            "credit v",
            "creditval",
            "creditv",
        ]
    )
    @parameter("item", regex=r"^([a-zA-Z ]|2[hH])+$", converter=RFItemConverter)
    async def credits_value(self, ctx: CommandEvent, item: Item):
        """Look up an item's value in item credits.

        Args:
            item: Name of the item to look up.
        """
        if item.soulbound:
            await ctx.message.reply(f"{item.name} is soulbound and cannot be redeemed.")
            return
        price = self.item_price_dict.get(item.name.lower(), 0)
        if price == 0:
            await ctx.message.reply(f"{item.name} is not redeemable.")
            return
        await ctx.message.reply(f"{item.name} is worth {price:,} item {pl(price, 'credit', 'credits')}.")

    @command(
        name="credits buy",
        aliases=[
            "creditsbuy",
            "credits redeem",
            "creditsredeem",
            "credits purchase",
            "creditspurchase",
            "credit buy",
            "creditbuy",
            "credit redeem",
            "creditredeem",
            "credit purchase",
            "creditpurchase",
        ]
    )
    @parameter("item", regex=r"^([a-zA-Z ]|2[hH])+$", converter=RFItemConverter)
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("count", converter=RangeInt(1, None))
    @checks(ChatOnly)
    async def credits_buy(self, ctx: CommandEvent, item: Item, count: int = 1, *, channel: RFChannel = 'this'):
        """Buy items with your item credits and receive them in-game.

        Args:
            item: Name of the item to buy.
            count: Number of items to buy.
            channel: Ravenfall channel to receive the items in.
        """
        if item.soulbound:
            await ctx.message.reply(f"{item.name} is soulbound and cannot be redeemed.")
            return
        price = self.item_price_dict.get(item.name.lower(), 0)
        if price == 0:
            await ctx.message.reply(f"{item.name} is not redeemable.")
            return
        msg = ctx.message
        player = await game_player(channel, msg.author_id, msg.author_login, chat_platform(msg))
        async with credit_locks[msg.author_id] as user_id:
            await self._buy_item(ctx, user_id, item, count, price, channel, player)

    async def _buy_item(
        self, ctx: CommandEvent, user_id: str, item: Item, count: int, price: int, channel: RFChannel,
        player: GamePlayer,
    ):
        async with get_async_session() as session:
            balance = await get_user_credits(session, user_id)
            if balance < price * count:
                await ctx.message.reply(
                    f"You do not have enough credits to purchase {count:,}× {item.name}{pl(count, '', '(s)')}. "
                    f"You have {balance:,} {pl(balance, 'credit', 'credits')}. "
                    f"You need {price * count:,} {pl(price * count, 'credit', 'credits')}.")
                return

        await ctx.message.reply(f"Sending you {count}× {item.name}{pl(count, "", "(s)")}...")
        try:
            await send_items(
                player.name, channel, item.name, count,
                on_busy=lambda: ctx.message.reply("The game is preparing a dungeon. Your items will be sent once it's ready."),
            )
        except OutOfItemsError as e:
            logger.error(f"Error in item redeem: {e}")
            await ctx.message.send(
                f"There are not enough {count:,}× {item.name}{pl(count, '', '(s)')} in stock. "
                "Your credits were not deducted."
            )
            return
        except PartialSendError as e:
            async with get_async_session() as session:
                trans_id = await add_credits(session, user_id, -price * e.items_sent, f"Shop purchase: {item.name} x{count}")
            await ctx.message.send(
                f"There were not enough {count:,}× {item.name}{pl(count, '', '(s)')} in stock. "
                f"You received {e.items_sent:,}× {item.name}{pl(e.items_sent, '', '(s)')}. "
                f"(ID: {trans_id})"
            )
            return
        except RecipientNotFoundError as e:
            logger.error(f"Error in command: {e}")
            await asyncio.sleep(0.5)
            await ctx.message.send(f"❌ Error: You are not in the game. Your credits were not deducted.")
            return
        except (CouldNotSendMessageError, CouldNotSendItemsError, GameTimeoutError, ItemNotFoundError) as e:
            logger.error(f"Error in command: {e}")
            await ctx.message.send(f"❌ Error: {e}. Your credits were not deducted.")
            return
        except Exception as e:
            logger.error(f"Unknown error occurred in command", exc_info=True)
            await ctx.message.send(f"❌ An unknown error occurred. Please try again later. Your credits were not deducted.")
            return

        async with get_async_session() as session:
            trans_id = await add_credits(session, user_id, -price * count, f"Shop purchase: {item.name} x{count}")
            balance -= price * count

        await asyncio.sleep(0.5)
        await ctx.message.reply(
            f"You have been given {count:,}× {item.name}{pl(count, '', '(s)')}. "
            f"(ID: {trans_id})"
        )


    @command(
        name="stock coins",
        aliases=[
            "stockcoins",
            "stock coin",
            "stockcoin",
            "credits stock coins",
            "credits stock coin",
            "creditsstockcoins",
            "creditsstockcoin",
            "credit stock coins",
            "credit stock coin",
            "creditstockcoins",
            "creditstockcoin",
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def stock_coins(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """Check how many coins are currently in stock.

        Args:
            channel: Ravenfall channel to check stock for.
        """
        count, uncounted = await self._read_stock(get_coins_count(channel))
        await ctx.message.reply(
            f"There {pl(count, 'is', 'are')} currently {count:,} {pl(count, 'coin', 'coins')} in stock"
            f"{NOT_ALL_COUNTED if uncounted else ''}."
        )

    @command(
        name="stock",
        aliases=[
            "credits stock",
            "creditsstock",
            "credit stock",
            "creditstock",
        ]
    )
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("item", regex=r"^([a-zA-Z ]|2[hH])+$", converter=RFItemConverter)
    async def stock_item(self, ctx: CommandEvent, item: Item, *, channel: RFChannel = 'this'):
        """Check how many of an item are currently in stock.

        Args:
            item: Name of the item to check.
            channel: Ravenfall channel to check stock for.
        """
        warning = ""
        if item.soulbound:
            warning = " (This item cannot be redeemed.)"
        elif not self.item_price_dict.get(item.name.lower(), 0):
            warning = " (This item cannot be redeemed because it has no price.)"
        _, count, uncounted = await self._read_stock(get_item_count(channel, item.name))
        await ctx.message.reply(
            f"There {pl(count, 'is', 'are')} currently {count:,}× {item.name}{pl(count, '', '(s)')} in stock"
            f"{NOT_ALL_COUNTED if uncounted else ''}.{warning}"
        )
    
    @command(name="stock all")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("paste", aliases=["text"])
    async def stock_all(self, ctx: CommandEvent, *, paste: bool = False, channel: RFChannel = 'this'):
        """Link the item page on the bot's site: every item, its price, and the town's live stock.

        Args:
            paste: Upload a text list of the stock counts and credit prices instead of
                linking the live page.
            channel: Ravenfall channel to list stock for.
        """
        settings = get_settings()
        # Without the push channel the page has no stock to show.
        if not paste and sitepush.enabled() and settings.site_public_url:
            login = await self._viewer_login(ctx.message)
            token = settings.site_push_token
            key = sign_viewer_key(key_secret(token), login) if login and token else None
            url = stock_site_url(settings.site_link_base, channel.channel_name, login, key)
            await ctx.message.reply(f"Items and stock: {url}")
            return
        url = await self._upload_stock_list(channel)
        await ctx.message.reply(f"Stock list: {url}")

    async def _viewer_login(self, msg: MessageEvent) -> str | None:
        """The Twitch login whose characters and credits the item page shows a chatter, None for nobody's.

        On Kick it's the login their account is linked to, never their Kick one, which can be a
        stranger's on Twitch.
        """
        if chat_platform(msg) == TWITCH:
            return msg.author_login
        if is_kick_only(msg.author_id):
            return None
        async with get_async_session() as session:
            user = await session.get(User, int(msg.author_id))
            name = user.name if user is not None else None
            seen = await twitch_ids_by_name(session, name) if name else []
        # They may have given up the name since, and the page goes by it
        if self.global_context.bot_twitch is not None and name:
            return name if await lookup_twitch_id(self.global_context, name) == str(msg.author_id) else None
        return name if seen == [int(msg.author_id)] else None

    async def _upload_stock_list(self, channel: RFChannel) -> str:
        """Upload `!stock all --paste`'s list for `channel` and return its link."""
        item_counts, uncounted = await self._read_stock(get_all_item_count(channel))
        out_str = [
            "Stock list for channel: " + channel.channel_name + (NOT_ALL_COUNTED if uncounted else ""),
            ""
        ]
        categories: dict[str, list[str]] = {group: [] for group in GROUPS}
        for item in ravenpy.get_all_items():
            if item.name not in item_counts:
                item_counts[item.name] = 0
        item_counts_list = sorted(list(item_counts.items()), key=lambda x: x[0])
        item_counts_list = sorted(item_counts_list, key=lambda x: getattr(ravenpy._items_name_data[x[0]].material, 'value', 0))
        item_counts_list = sorted(item_counts_list, key=lambda x: x[1] > 0, reverse=True)
        item_cols = 27
        num_cols = 6
        price_cols = 7
        out_str.append(f"  {'Item'.ljust(item_cols)} {'Stock'.rjust(num_cols)}  {'Price'.rjust(price_cols)}")
        out_str.append("")
        for item_name, count in item_counts_list:
            item = ravenpy._items_name_data[item_name]
            count = 0
            if item.name in item_counts:
                count = item_counts[item.name]
            price = self.item_price_dict.get(item.name.lower(), 0)
            warning = ""
            if item.soulbound:
                warning = " (Cannot be redeemed.)"
            elif not price:
                warning = " (Cannot be redeemed: no price.)"
            price_str = f"{price:,}" if price and not item.soulbound else "-"
            item_str = f"{item.name.ljust(item_cols)} {str(count).rjust(max(0, min(num_cols, (item_cols+6) - len(item.name) )))}  {price_str.rjust(price_cols)}"
            item_str = fill_whitespace(item_str, ".")
            item_str = f"  {item_str}{warning}"
            categories[item_group(item)].append(item_str)
        for category_name, items in categories.items():
            if not items:
                continue
            out_str.append(f"{category_name} --- -- -- - -")
            out_str.extend(items)
            out_str.append("")        
        return await upload_to_bin("\n".join(out_str))

    @command(name="giftto")
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("item_name", regex=r"^[a-zA-Z ]+$")
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def giftto(self, ctx: CommandEvent, recipient_name: AccountName, item_name: str, count: int, *, channel: RFChannel = 'this'):
        """Gift items or coins from stock to a player in-game.

        Args:
            recipient_name: Username of the recipient, or kick:name or twitch:name.
            item_name: Name of the item to gift, or "coins".
            count: Number of items or coins to gift (0 defaults to 1).
            channel: Ravenfall channel to send the gift in.
        """
        if count == 0:
            count = 1
        player = await named_player(self.global_context, channel, recipient_name, chat_platform(ctx.message))

        on_busy = lambda: ctx.message.reply("The game is preparing a dungeon. Gifting once it's ready...")
        try:
            if item_name.lower() == "coins":
                await send_coins(player.name, channel, count, on_busy=on_busy)
            else:
                await send_items(player.name, channel, item_name, count, on_busy=on_busy)
        except OutOfItemsError as e:
            logger.error(f"Error in item redeem: {e}")
            await ctx.message.send(f"There are not enough items in stock.")
            return
        except RecipientNotFoundError as e:
            logger.error(f"Error in command: {e}")
            await asyncio.sleep(0.5)
            await ctx.message.send(f"❌ Error: {recipient_name} is not in the game.")
            return
        except (CouldNotSendMessageError, CouldNotSendItemsError, GameTimeoutError, ItemNotFoundError, PartialSendError) as e:
            logger.error(f"Error in command: {e}")
            await ctx.message.send(f"❌ Error: {e}")
            return
        except Exception as e:
            logger.error(f"Unknown error occurred in command", exc_info=True)
            await ctx.message.send(f"❌ An unknown error occurred. Please try again later.")
            return
            
        await asyncio.sleep(0.5)
        await ctx.message.reply("Okay")


    @command(
        name="addcredits",
        aliases=[
            "addcredit",
            "add credit",
            "add credits",
        ]
    )
    @checks(MinPermissionLevel(UserRole.ADMINISTRATOR))
    async def addcredits(self, ctx: CommandEvent, recipient_name: str, amount: int):
        """Add item credits to a user's credit balance.

        Args:
            recipient_name: Username of the recipient, or kick:name or twitch:name.
            amount: Number of item credits to add.
        """
        user = await find_user(self.global_context, recipient_name, prefer=chat_platform(ctx.message))
        if user.user_id is None:
            if user.platform == TWITCH and self.global_context.bot_twitch is None:
                await ctx.message.reply("Twitch isn't connected, so I can't look up that user right now.")
            else:
                await ctx.message.reply(f"User {user.name} not found")
            return

        async with get_async_session() as session:
            trans_id = await add_credits(session, user.user_id, amount, f"Added by {ctx.message.author_login}")
            await ctx.message.reply(f"Gave {amount:,} {pl(amount, 'credit', 'credits')} to {user.name}. (ID: {trans_id})")


    @on_twitch_redeem(lambda e: e.redeem_name == "Restart Ravenfall", max_age=300, refund_after_crash=True)
    async def restart_ravenfall(self, ctx: TwitchRedemptionEvent | KickRedemptionEvent, result: bool):
        channel = self.global_context.ravenfall_manager.get_channel(channel_id=ctx.room_id)
        if channel is None:
            await ctx.cancel()
            return

        task = channel.queue_restart(30, label="Restart triggered manually", reason=RestartReason.USER)
        if task:
            await ctx.send("Ravenfall will restart in 30 seconds!") 
            await ctx.fulfill()
        else:
            await ctx.send("A restart is already scheduled!")
            await ctx.cancel()
            
    @on_twitch_redeem(lambda e: e.redeem_name == "Restart RavenBot", max_age=300, refund_after_crash=True)
    async def restart_ravenbot(self, ctx: TwitchRedemptionEvent | KickRedemptionEvent, result: bool):
        channel = self.global_context.ravenfall_manager.get_channel(channel_id=ctx.room_id)
        if channel is None:
            await ctx.cancel()
            return

        if channel.link.hosted:
            await ctx.send("This town uses the hosted RavenBot, which I can't restart.")
            await ctx.cancel()
            return

        await ctx.send("Restarting RavenBot...")
        await channel.restart_ravenbot()
        await ctx.send("Done!")

    @on_twitch_redeem(
        lambda e: e.redeem_name == "Queue Dungeon scroll", max_age=1800, refund_after_crash=True, lane="scrolls",
    )
    async def queue_dungeon(self, ctx: TwitchRedemptionEvent | KickRedemptionEvent, result: bool):
        channel = self.global_context.ravenfall_manager.get_channel(channel_id=ctx.room_id)
        if channel is None:
            await ctx.cancel()
            return
        
        queue_size = 0
        queue_size += channel.get_scroll_count_in_queue('dungeon') * DUNGEON_SCROLL_SIZE
        queue_size += channel.get_scroll_count_in_queue('raid') * RAID_SCROLL_SIZE
        if queue_size >= MAX_QUEUE_SIZE:
            await ctx.cancel()
            raise CommandError("The queue is full.")
        if queue_size + DUNGEON_SCROLL_SIZE > MAX_QUEUE_SIZE:
            await ctx.cancel()
            raise CommandError("The queue does not have enough space for a Dungeon Scroll.")
        
        queue_is_empty = queue_size == 0 and (not channel.event in (RFChannelEvent.DUNGEON, RFChannelEvent.RAID))
        
        try:
            if queue_is_empty:
                await channel.add_scroll_to_queue('dungeon')
            else:
                await channel.add_scroll_to_queue('dungeon', ctx)
        except OutOfStockError:
            raise CommandError("We are out of dungeon scrolls.")
        except StockUnknown:
            raise CommandError("Could not check the dungeon scroll stock. Try again later.")
        
        await ctx.send("Added a Dungeon Scroll to the queue.")
        if queue_is_empty:
            await ctx.cancel()
            return
        
    @on_twitch_redeem(
        lambda e: e.redeem_name == "Queue Raid scroll", max_age=1800, refund_after_crash=True, lane="scrolls",
    )
    async def queue_raid(self, ctx: TwitchRedemptionEvent | KickRedemptionEvent, result: bool):
        channel = self.global_context.ravenfall_manager.get_channel(channel_id=ctx.room_id)
        if channel is None:
            await ctx.cancel()
            return

        queue_size = 0
        queue_size += channel.get_scroll_count_in_queue('dungeon') * DUNGEON_SCROLL_SIZE
        queue_size += channel.get_scroll_count_in_queue('raid') * RAID_SCROLL_SIZE
        if queue_size >= MAX_QUEUE_SIZE:
            await ctx.cancel()
            raise CommandError("The queue is full.")
        if queue_size + RAID_SCROLL_SIZE > MAX_QUEUE_SIZE:
            await ctx.cancel()
            raise CommandError("The queue does not have enough space for a Raid Scroll.")

        queue_is_empty = queue_size == 0 and (not channel.event in (RFChannelEvent.DUNGEON, RFChannelEvent.RAID))

        try:
            if queue_is_empty:
                await channel.add_scroll_to_queue('raid')
            else:
                await channel.add_scroll_to_queue('raid', ctx)
        except OutOfStockError:
            raise CommandError("We are out of raid scrolls.")
        except StockUnknown:
            raise CommandError("Could not check the raid scroll stock. Try again later.")
        
        await ctx.send("Added a Raid Scroll to the queue.")
        if queue_is_empty:
            await ctx.cancel()
            return
            
    @command(aliases=['queue_scroll', 'qs', 'queuescrolls', 'queue_scrolls'])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @parameter("scroll_type", aliases=["type", "t"], converter=Choice(['dungeon', 'raid', 'refund']))
    async def queuescroll(self, ctx: CommandEvent, scroll_type: str, count: int = 1, *, channel: RFChannel = 'this'):
        """Queue dungeon or raid scrolls, or refund your queued scrolls.

        Each queued scroll costs 25 item credits, except the first scroll when
        the queue and active event are empty. Use "refund" to remove your
        queued scrolls and get your credits back.

        Args:
            scroll_type: Scroll type ("dungeon" or "raid"), or "refund".
            count: Number of scrolls to queue.
            channel: Ravenfall channel whose scroll queue to modify.
        """
        if channel is None:
            await ctx.message.reply("Channel not found.")
            return

        async with credit_locks[ctx.message.author_id] as user_id:
            if scroll_type == 'refund':
                await self._refund_queued_scrolls(ctx, user_id, channel)
            else:
                await self._queue_scrolls(ctx, user_id, scroll_type, count, channel)

    async def _refund_queued_scrolls(self, ctx: CommandEvent, user_id: str, channel: RFChannel):
        removed = await channel.refund_user_scrolls(user_id)
        if not removed:
            raise CommandError("You have no refundable scrolls in the queue.")
        dungeons = sum(1 for x in removed if x.scroll == ScrollType.DUNGEON)
        raids = sum(1 for x in removed if x.scroll == ScrollType.RAID)
        refunded_credits = sum(x.credits_spent for x in removed)
        parts = []
        if dungeons:
            parts.append(f"{dungeons} Dungeon {pl(dungeons, 'Scroll', 'Scrolls')}")
        if raids:
            parts.append(f"{raids} Raid {pl(raids, 'Scroll', 'Scrolls')}")
        await ctx.message.reply(
            f"Removed {' and '.join(parts)} from the queue. "
            f"{refunded_credits:,} item {pl(refunded_credits, 'credit', 'credits')} {pl(refunded_credits, 'was', 'were')} refunded."
        )

    async def _queue_scrolls(self, ctx: CommandEvent, user_id: str, scroll_type: str, count: int, channel: RFChannel):
        scroll_type = scroll_type.lower()
        cost = 0
        scroll_size = 0
        
        if scroll_type == 'dungeon':
            cost = 25
            scroll_size = DUNGEON_SCROLL_SIZE
        elif scroll_type == 'raid':
            cost = 25
            scroll_size = RAID_SCROLL_SIZE
            
        queue_size = 0
        queue_size += channel.get_scroll_count_in_queue('dungeon') * DUNGEON_SCROLL_SIZE
        queue_size += channel.get_scroll_count_in_queue('raid') * RAID_SCROLL_SIZE

        if queue_size >= MAX_QUEUE_SIZE:
            raise CommandError("The queue is full.")

        available_space = MAX_QUEUE_SIZE - queue_size
        if available_space < scroll_size:
            raise CommandError(f"The queue does not have enough space for a {scroll_type.capitalize()} Scroll.")
         
        user_maximum = 99
        if not any(role.level() >= UserRole.MODERATOR.level() for role in ctx.message.author_roles):
            user_maximum = NON_MOD_MAX_BATCH_SCROLLS

        queue_is_empty = queue_size == 0 and (not channel.event in (RFChannelEvent.DUNGEON, RFChannelEvent.RAID))
        queue_was_empty = queue_is_empty

        max_queue_add = available_space // scroll_size
        if queue_is_empty:
            max_queue_add += 1
        max_user_add = user_maximum // scroll_size
        max_can_add = min(max_queue_add, max_user_add)
        
        to_add = min(count, max_can_add)
        total_cost = to_add * cost

        async with get_async_session() as session:
            balance = await get_user_credits(session, user_id)
            if balance < total_cost:
                can_afford = balance // cost
                if can_afford == 0:
                    raise CommandError(
                        f"You do not have enough credits to queue a {scroll_type.capitalize()} Scroll. "
                        f"You have {balance:,} {pl(balance, 'credit', 'credits')}. "
                        f"You need {cost:,} {pl(cost, 'credit', 'credits')}."
                    )
                # Adjust to what they can afford
                to_add = can_afford
                total_cost = to_add * cost

        added_count = 0
        stock_known = True
        try:
            for _ in range(to_add):
                if queue_is_empty:
                    await channel.add_scroll_to_queue(scroll_type)
                    queue_is_empty = False
                else:
                    await channel.add_scroll_to_queue(scroll_type, None, user_id, cost)
                added_count += 1
        except OutOfStockError:
             pass
        except StockUnknown as e:
             logger.warning(f"Couldn't check the scroll stock of {channel.channel_name}: {e}")
             stock_known = False

        if added_count == 0 and not stock_known:
            raise CommandError(f"Could not check the {scroll_type} scroll stock. Try again later.")
        if added_count == 0:
            raise CommandError(f"We are out of {scroll_type} scrolls.")

        if queue_was_empty:
            final_cost = (added_count-1) * cost
        else:
            final_cost = added_count * cost
            
        trans_id = None
        if final_cost > 0:
            async with get_async_session() as session:
                trans_id = await add_credits(session, user_id, -final_cost, f"Queued {scroll_type} scroll x{added_count}")
        
        msg = f"Added {added_count} {scroll_type.capitalize()} {pl(added_count, 'Scroll', 'Scrolls')} to the queue."
        
        if final_cost > 0:
            msg += f" {final_cost} item credits were deducted. Refund with !qs refund. (ID: {trans_id})"
        else:
            msg += f" No item credits were deducted."
            
        if added_count < count:
            if max_queue_add < count and added_count == max_queue_add:
                 msg += " (Queue is full)"
            elif max_user_add < count and added_count == max_user_add:
                 msg += f" (Limit {max_user_add} at a time)"
            elif balance < (count * cost) and added_count == (balance // cost):
                 msg += " (Not enough credits)"
            elif not stock_known:
                 msg += " (Could not check the stock for more)"
            else:
                 msg += " (Ran out of stock)"
        
        await ctx.message.reply(msg)

    @command(aliases=['scroll_queue', 'sq'])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    async def scrollqueue(self, ctx: CommandEvent, *, channel: RFChannel = 'this'):
        """View the scrolls currently in the scroll queue.

        Args:
            channel: Ravenfall channel whose scroll queue to inspect.
        """
        total = channel.get_scroll_queue_length()
        queue_content_text = []
        last = ScrollType.NONE
        streak = 0
        total_unit_usage = 0
        for item in [x.scroll for x in channel.scroll_queue] + [ScrollType.NONE]:
            if item == last:
                streak += 1
                continue
            if last == ScrollType.RAID:
                queue_content_text.append(
                    f"{streak}x Raid"
                )
                total_unit_usage += streak * RAID_SCROLL_SIZE
            elif last == ScrollType.DUNGEON:
                queue_content_text.append(
                    f"{streak}x Dungeon"
                )
                total_unit_usage += streak * DUNGEON_SCROLL_SIZE
            streak = 1
            last = item
            
        if total == 0:
            await ctx.message.reply("The queue is empty.")
            return
        await ctx.message.reply(
            f"{total} {pl(total, 'scroll', 'scrolls')} {pl(total, 'is', 'are')} in the queue. ({total_unit_usage}/{MAX_QUEUE_SIZE} units) "
            f"Contents: {', '.join(queue_content_text)}"
        )
        
    @command(aliases=['csq', 'trimscrollqueue', 'tsq'])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def clearscrollqueue(self, ctx: CommandEvent, start_pos: int = 0, *, channel: RFChannel = 'this'):
        """Remove scrolls from the scroll queue starting at a given position.

        Args:
            start_pos: Zero-based queue index from which to remove all following scrolls.
            channel: Ravenfall channel whose scroll queue to trim.
        """
        len_before = channel.get_scroll_queue_length()
        await channel.remove_scrolls_from_queue(start_pos)
        len_after = channel.get_scroll_queue_length()
        removed = len_before - len_after
        await ctx.message.reply(
            f"{removed} {pl(removed, 'scroll', 'scrolls')} were removed from the queue."
        )

