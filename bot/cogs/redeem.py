"""Commands that make channel rewards.

On Kick only the app that made a reward can accept and refund its redemptions, so rewards for the bot
have to be made here. The bot never makes one by itself.
"""

from ..commands.cog import Cog
from ..commands.checks import ChatOnly, MinPermissionLevel
from ..commands.decorators import command, checks
from ..commands.enums import UserRole
from ..commands.events import CommandEvent, KickMessageEvent, TwitchMessageEvent
from ..commands.exceptions import CommandError
from ..kick.api import MAX_REWARDS, KickError, KickUnavailable, Reward
from ..kick.rewards import (
    STANDARD_REWARDS_PATH, KickRewards, load_standard_rewards, missing_rewards, reward_problem, same_title,
)

NOT_OURS = "If it wasn't made with this command, I can't handle it: delete it on Kick and make it again here."


class RedeemCog(Cog):
    """Cog exposing simple reward management commands."""
    @command(name="createreward")
    @checks(ChatOnly, MinPermissionLevel(UserRole.MODERATOR))
    async def createreward(self, ctx: CommandEvent, title: str = "New reward", cost: int = 1000, prompt: str = None):
        """Create a custom channel point reward.

        On Kick the bot can only accept and refund rewards made with this command.

        Args:
            title: Title of the channel point reward.
            cost: Cost of the reward in channel points.
            prompt: Optional description shown to viewers when redeeming.
        """
        m = ctx.message
        if isinstance(m, KickMessageEvent):
            await self._create_on_kick(m, title.strip(), cost, (prompt or "").strip())
            return
        await self._create_on_twitch(m, title, cost, prompt)

    async def _create_on_twitch(self, m: TwitchMessageEvent, title: str, cost: int, prompt: str | None):
        if m.channel_twitch is None:
            await m.reply("This channel has no Twitch login for its channel points.")
            return
        await m.channel_twitch.create_custom_reward(
            m.room_id,
            title,
            cost = cost,
            prompt = prompt
        )
        await m.reply("Created reward")

    def _kick_rewards(self) -> KickRewards:
        rewards = self.global_context.kick_rewards
        if rewards is None:
            raise CommandError("Kick isn't connected.")
        return rewards

    async def _existing(self, m: KickMessageEvent) -> list[Reward]:
        try:
            return await self._kick_rewards().rewards(m.room_id)
        except KickError as e:
            raise CommandError(f"I couldn't read this channel's rewards: {e}")

    def _switched_off(self, m: KickMessageEvent) -> str:
        """A warning in a town where redemptions aren't handled, "" elsewhere."""
        config = self._kick_rewards().config_of(m.room_id)
        if config is not None and config.channel_points_redeems:
            return ""
        return " Nothing happens when they're redeemed until channel_points_redeems is on for this town in channels.json."

    async def _create_on_kick(self, m: KickMessageEvent, title: str, cost: int, description: str):
        rewards = self._kick_rewards()
        if problem := reward_problem(title, cost, description):
            raise CommandError(problem)
        existing = await self._existing(m)
        if any(same_title(x.title) == same_title(title) for x in existing):
            raise CommandError(f"There's already a reward called \"{title}\". {NOT_OURS}")
        if len(existing) >= MAX_REWARDS:
            raise CommandError(f"This channel already has {len(existing)} rewards, and Kick allows {MAX_REWARDS}.")
        try:
            await rewards.create(m.room_id, title, cost, description)
        except KickError as e:
            raise CommandError(self._create_error(title, e))
        if rewards.handles(title):
            note = self._switched_off(m)
        else:
            note = " I do nothing when it's redeemed, because I don't know a reward with that title."
        await m.reply(f"Created the reward \"{title}\" for {cost:,} points.{note}")

    @staticmethod
    def _create_error(title: str, error: KickError) -> str:
        if isinstance(error, KickUnavailable) and error.may_have_worked:
            return f"Kick didn't say if it created \"{title}\" ({error}). Look at the channel's rewards before trying again."
        return f"Kick didn't create \"{title}\": {error}"

    @command(name="createrewards")
    @checks(ChatOnly, MinPermissionLevel(UserRole.MODERATOR))
    async def createrewards(self, ctx: CommandEvent, confirm: str = ""):
        """Create all the rewards the bot handles on Kick, except those that exist already.

        Without "confirm" it only says what it would create. The titles and costs are in
        data/kick_rewards.yaml.

        Args:
            confirm: Type "confirm" to create them.
        """
        m = ctx.message
        if not isinstance(m, KickMessageEvent):
            raise CommandError("This only works in Kick chat.")
        if confirm and confirm.lower() != "confirm":
            raise CommandError(f"Use {ctx.prefix}createrewards, or {ctx.prefix}createrewards confirm.")
        rewards = self._kick_rewards()
        try:
            standard = load_standard_rewards()
        except ValueError as e:
            raise CommandError(f"There's a mistake in {STANDARD_REWARDS_PATH.name}: {e}")
        existing = await self._existing(m)
        missing = missing_rewards(standard, existing, rewards.config_of(m.room_id))
        titles = {same_title(x.title) for x in existing}
        there = [x.title for x in standard if same_title(x.title) in titles]
        skipped = f" Already there: {', '.join(there)}. {NOT_OURS.replace('it', 'one', 1)}" if there else ""
        if not missing:
            await m.reply(f"There's nothing to create.{skipped}")
            return
        if len(existing) + len(missing) > MAX_REWARDS:
            raise CommandError(
                f"This channel has {len(existing)} rewards and {len(missing)} are missing, but Kick allows {MAX_REWARDS}.")
        if not confirm:
            listed = ", ".join(f"{x.title} ({x.cost:,})" for x in missing)
            await m.reply(f"This would create {len(missing)}: {listed}. To do it: {ctx.prefix}createrewards confirm.{skipped}")
            return
        created = []
        for reward in missing:
            try:
                await rewards.create(m.room_id, reward.title, reward.cost, reward.description)
            except KickError as e:
                raise CommandError(
                    f"Created {len(created)} of {len(missing)}. {self._create_error(reward.title, e)}. "
                    f"Use {ctx.prefix}createrewards again for the rest"
                )
            created.append(reward.title)
        unknown = [x for x in created if not rewards.handles(x)]
        note = f" I don't know what to do with: {', '.join(unknown)}." if unknown else ""
        await m.reply(f"Created {len(created)}: {', '.join(created)}.{note}{self._switched_off(m)}{skipped}")
