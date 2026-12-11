"""`!autorefund` and the "Claim auto join refund" reward: auto join coins back from town stock.

Refunds are recorded in towns with `autojoin_refunds` on (bot/autojoinrefund.py)
and pool across towns; a player claims them in any such town they are in.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from utils.routines import routine

from .. import autojoinrefund
from ..autojoinrefund import CLAIM_LIMIT, LimitReached, NothingToClaim, TownLimitReached
from ..commands.checks import MinPermissionLevel, TwitchOnly
from ..commands.cog import Cog
from ..commands.decorators import checks, command, cooldown, on_twitch_redeem, parameter
from ..commands.enums import BucketType, UserRole
from ..commands.events import CommandEvent, TwitchRedemptionEvent
from ..config import get_settings
from ..gameio import (
    BaseItemSendException,
    CouldNotSendItemsError,
    CouldNotSendMessageError,
    GameTimeoutError,
    OutOfItemsError,
    PartialSendError,
    RecipientNotFoundError,
)
from ..gifting import send_coins
from ..multichat_command import get_char_info
from .redeem_rf import credit_locks

logger = logging.getLogger(__name__)

REDEEM_NAME = "Claim auto join refund"


async def multichat_char_ids() -> set[str] | None:
    """IDs of the characters multichat controls, or None if multichat didn't answer."""
    resp = await get_char_info()
    if resp.get("status") != 200 or not isinstance(resp.get("data"), list):
        logger.warning(f"Multichat get_char_info failed: {resp.get('error')!r}")
        return None
    return {str(c["id"]) for c in resp["data"] if isinstance(c, dict) and c.get("id")}


class AutoJoinRefundCog(Cog):
    help_doc = f"""
    **Auto-join refunds**

    In towns with refunds enabled, every raid or dungeon you auto-join (`!raid join on`, `!dungeon join on`)
    is refunded at the game's cost: 3 × your combat level for a raid (up to 1,500) and 5 × your combat level
    for a dungeon (up to 2,500), even if you joined for free.

    - `!autorefund` sends your refunds as coins from town stock. Refunds pool across towns and can be claimed
      in any participating town you're currently in. The *{REDEEM_NAME}* Channel Point reward does the same,
      and refunds your points if nothing could be sent.
    - `!autorefund balance` shows your unclaimed refunds and how much you can claim right now.
    - You can claim up to {CLAIM_LIMIT:,} coins per 12 hours, oldest refunds first.
    """

    async def setup(self):
        self.purge.start()

    async def stop(self):
        self.purge.cancel()

    @routine(delta=timedelta(hours=1), wait_remainder=True, max_attempts=None)
    async def purge(self):
        await autojoinrefund.purge_old_refunds()

    def _town(self, *, channel_id: str | None = None, channel_name: str | None = None):
        manager = getattr(self.global_context, "ravenfall_manager", None)
        if manager is None:
            return None
        return manager.get_channel(channel_id=channel_id, channel_name=channel_name)

    async def _claim(self, town, user_id: str, login: str, on_busy) -> tuple[bool, str]:
        """Claim for a user in a town. Returns (whether coins were sent, the reply)."""
        player = await town.get_player(login)
        if player == {}:
            return False, "You're not in the game. Join the town first, then try again."
        try:
            async with credit_locks[str(user_id)]:
                result = await autojoinrefund.claim(
                    user_id, town.channel_id,
                    lambda coins: send_coins(login, town, coins, on_busy=on_busy),
                    town_daily_limit=town.autojoin_refund_daily_limit,
                )
        except NothingToClaim:
            return False, "You have no auto-join refunds to claim."
        except LimitReached as e:
            return False, autojoinrefund.limit_text(e.balance)
        except TownLimitReached:
            return False, "This town has reached its daily auto-join refund limit. Try again later."
        except OutOfItemsError:
            return False, "Not enough coins in stock to send your refund right now."
        except RecipientNotFoundError as e:
            if e.items_sent:
                return True, f"Sent {e.items_sent:,} coins before you left the game. Claim again for the rest."
            return False, "You're not in the game. Join the town first, then try again."
        except PartialSendError as e:
            logger.error(f"Partial send in auto join refund claim for {login}: {e}")
            return True, (f"Sent {e.items_sent:,} coins before stock ran out. Claim again later for the rest. "
                          f"(pinging @{get_settings().owner_twitch_username})")
        except (CouldNotSendMessageError, CouldNotSendItemsError, GameTimeoutError, BaseItemSendException) as e:
            logger.error(f"Error in auto join refund claim for {login}: {e}")
            if e.items_sent:
                return True, f"Sent {e.items_sent:,} coins before an error occurred ({e}). Claim again for the rest."
            return False, f"❌ Error: {e}. Please try again."
        except Exception:
            logger.error(f"Unknown error in auto join refund claim for {login}", exc_info=True)
            return False, "❌ An unknown error occurred. Please try again later."
        return True, autojoinrefund.sent_text(result)

    @command(name="autorefund", aliases=["autojoinrefund", "autorefund claim"])
    @checks(TwitchOnly)
    @cooldown(1, 10, BucketType.USER)
    async def autorefund(self, ctx: CommandEvent):
        """Claim your auto join refunds: the coins raid and dungeon auto joins cost you, from town stock."""
        msg = ctx.message
        town = self._town(channel_name=msg.room_name)
        if town is None:
            return
        if not town.autojoin_refunds:
            await msg.reply("Auto-join refunds aren't enabled in this town.")
            return
        _, reply = await self._claim(
            town, msg.author_id, msg.author_login,
            on_busy=lambda: msg.reply("The game is preparing a dungeon. Your coins will be sent once it's ready."),
        )
        await msg.reply(reply)

    @command(name="autorefund balance", aliases=["autojoinrefund balance", "autorefund bal"])
    @checks(TwitchOnly)
    @cooldown(1, 5, BucketType.USER)
    async def autorefund_balance(self, ctx: CommandEvent):
        """Show your unclaimed auto join refunds and how much you can claim now."""
        msg = ctx.message
        town = self._town(channel_name=msg.room_name)
        if town is None:
            return
        b = await autojoinrefund.balance(
            msg.author_id, channel_id=town.channel_id,
            town_daily_limit=getattr(town, "autojoin_refund_daily_limit", 0),
        )
        await msg.reply(autojoinrefund.balance_text(b))

    @command(
        name="autorefund total",
        aliases=[
            "autojoinrefund total",
            "autorefund balance all",
            "autojoinrefund balance all",
            "autorefund bal all",
            "autorefund all",
            "autojoinrefund all",
        ],
    )
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    @cooldown(1, 5, BucketType.USER)
    @parameter("all_", display_name="all", aliases=["a"])
    async def autorefund_total(self, ctx: CommandEvent, all_: bool = False) -> None:
        """Show the combined unclaimed auto-join refund balance across all users.

        Characters multichat controls aren't counted; `-a` counts every character.
        """
        if all_:
            total = await autojoinrefund.total_balance()
            await ctx.message.reply(autojoinrefund.total_balance_text(total))
            return
        char_ids = await multichat_char_ids()
        if char_ids is None:
            await ctx.message.reply("Couldn't get multichat's characters. Use -a to count every character.")
            return
        total = await autojoinrefund.total_balance(exclude_char_ids=char_ids)
        await ctx.message.reply(
            autojoinrefund.total_balance_text(total) + " Multichat characters aren't counted (-a counts them)."
        )

    @on_twitch_redeem(lambda e: e.redeem_name == REDEEM_NAME)
    async def claim_redeem(self, ctx: TwitchRedemptionEvent, result=None):
        town = self._town(channel_id=ctx.data.broadcaster_user_id)
        if town is None:
            return
        if not town.autojoin_refunds:
            await ctx.cancel()
            await ctx.send(f"@{ctx.data.user_login} Auto-join refunds aren't enabled in this town. Your points were refunded.")
            return
        sent, reply = await self._claim(
            town, ctx.data.user_id, ctx.data.user_login,
            on_busy=lambda: ctx.send("The game is preparing a dungeon. Your coins will be sent once it's ready."),
        )
        if sent:
            await ctx.fulfill()
        else:
            await ctx.cancel()
            reply += " Your points were refunded."
        await asyncio.sleep(0.5)
        await ctx.send(f"@{ctx.data.user_login} {reply}")
