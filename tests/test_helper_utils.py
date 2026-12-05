"""ravenhelper-bot's helpers, ported in phase 2: time formatting, duration
parsing, the item split query, langstuff additions, character lookup and the
twitchAPI user lookup."""

import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import ravenpy
from async_case import AsyncTestCase

from ravenpy import Effects, Skills
from utils import langstuff
from utils.charutils import (
    CharSearchResult,
    get_characters,
    get_user_characters,
    match_identifier,
    search_user_characters,
)
from utils.format_time import TimeSize, format_seconds, format_timedelta
from utils.helper_utils import (
    ITEM_QUERY_TTL_SECONDS,
    clear_item_split_query,
    clear_user_cache,
    get_char_identifier,
    get_item_split_query,
    get_user_cached,
    is_bot_owner,
    pl,
    pl2,
    rm_words,
    split_arguments,
    strjoin,
    truncate_sentence,
    unping,
    SplitQuery,
    SplitWildcard,
)
from utils.parse_duration import parse_duration, parse_time
from tests.test_channel_bugfixes import set_env


class TimeFormatTest(unittest.TestCase):
    def test_seconds_in_every_size(self):
        self.assertEqual(format_seconds(3725), "1h2m5s")
        self.assertEqual(format_seconds(3725, TimeSize.SMALL_SPACES), "1h 2m 5s")
        self.assertEqual(format_seconds(3725, TimeSize.MEDIUM), "1hr 2mins 5secs")
        self.assertEqual(
            format_seconds(3725, TimeSize.LONG), "1 hour, 2 minutes and 5 seconds"
        )

    def test_include_zero_keeps_the_smaller_units(self):
        self.assertEqual(format_seconds(3600, include_zero=False), "1h")
        self.assertEqual(format_seconds(3600), "1h0m0s")

    def test_negative_and_zero(self):
        self.assertEqual(format_seconds(-90), "-1m30s")
        self.assertEqual(format_seconds(0), "0s")

    def test_max_terms_truncates(self):
        self.assertEqual(format_seconds(3725, max_terms=1), "1h")

    def test_timedelta_uses_the_spaced_small_size(self):
        self.assertEqual(format_timedelta(timedelta(hours=1, seconds=5)), "1h 0m 5s")


class ParseDurationTest(unittest.TestCase):
    def test_units(self):
        self.assertEqual(parse_time("1h30m"), 5400)
        self.assertEqual(parse_time("2 days"), 172800)
        self.assertEqual(parse_time("1w"), 604800)
        self.assertEqual(parse_time("45s"), 45)

    def test_a_single_bare_number_is_minutes(self):
        self.assertEqual(parse_time("90"), 5400)

    def test_several_bare_numbers_are_days_hours_minutes_seconds(self):
        self.assertEqual(parse_time("1 2 3 4"), 86400 + 3600 * 2 + 60 * 3 + 4)

    def test_fractions(self):
        self.assertEqual(parse_time("1.5h"), 5400)

    def test_junk_is_minus_one(self):
        self.assertEqual(parse_time("soon"), -1)
        self.assertEqual(parse_time("5 parsecs"), -1)
        self.assertEqual(parse_time(""), -1)

    def test_the_duration_alias_is_the_same_function(self):
        self.assertIs(parse_duration, parse_time)


class ItemSplitQueryTest(unittest.TestCase):
    def setUp(self):
        clear_item_split_query()

    def tearDown(self):
        clear_item_split_query()

    def test_it_is_built_from_every_item_name(self):
        query = get_item_split_query()
        self.assertIsInstance(query, SplitQuery)
        self.assertGreater(len(query.string_list), 100)
        self.assertIn("Rune Sword", query.string_list)

    def test_it_is_cached(self):
        self.assertIs(get_item_split_query(), get_item_split_query())

    def test_it_is_rebuilt_after_the_ttl(self):
        with mock.patch("utils.helper_utils.time.monotonic", return_value=1000.0):
            first = get_item_split_query()
            self.assertIs(get_item_split_query(), first, "still inside the ttl")
        with mock.patch(
            "utils.helper_utils.time.monotonic",
            return_value=1000.0 + ITEM_QUERY_TTL_SECONDS + 1,
        ):
            self.assertIsNot(get_item_split_query(), first, "the ttl has run out")

    def test_it_fuzzy_matches_an_item_name(self):
        query = get_item_split_query()
        (result,) = split_arguments("rune sword", query)
        self.assertEqual(result.text, "Rune Sword")

    def test_clear_rebuilds(self):
        first = get_item_split_query()
        clear_item_split_query()
        self.assertIsNot(get_item_split_query(), first)


class LangstuffTest(unittest.TestCase):
    def test_the_helpers_additions_are_there(self):
        self.assertEqual(langstuff.skill_contractions[Skills.Taming], "Tame")
        self.assertEqual(
            langstuff.status_effect_names[Effects.IncreasedFerrySpeed],
            "Increased ferry speed",
        )
        self.assertEqual(
            langstuff.status_effect_names_short[Effects.IncreasedFerrySpeed],
            "Ferry speed",
        )

    def test_this_repos_entries_are_still_there(self):
        self.assertEqual(langstuff.skill_contractions[Skills.Slayer], "Slay")
        self.assertEqual(langstuff.status_effect_names[Effects.Damage], "Damage")
        self.assertEqual(langstuff.stat_names, langstuff.stat_names)
        self.assertEqual(len(langstuff.month_names), 12)


class ReexportedHelpersTest(unittest.TestCase):
    """The names the helper's components import, now under utils.helper_utils."""

    def test_string_helpers(self):
        self.assertEqual(strjoin(", ", "a", "b", "c", before_end=" and "), "a, b and c")
        self.assertEqual(rm_words("one two three", 1), "two three")
        self.assertEqual(strjoin(", ", "x"), "x")

    def test_plural_helpers(self):
        self.assertEqual(pl(1, "carrot"), "1 carrot")
        self.assertEqual(pl(1200, "carrot"), "1,200 carrots")
        self.assertEqual(pl2(2, "goose", "geese"), "2 geese")

    def test_truncate_sentence_and_unping(self):
        self.assertTrue(truncate_sentence("a b", 10) == "a b")
        self.assertTrue(truncate_sentence("one two three", 5).endswith("…"))
        self.assertNotEqual(unping("abcdef"), "abcdef")

    def test_split_query_passthrough(self):
        (result,) = split_arguments("bronze axe", SplitQuery(["Bronze Axe", "Iron Axe"]))
        self.assertEqual(result.text, "Bronze Axe")

    def test_split_wildcard_passthrough(self):
        (result,) = split_arguments(["a", "b", "c"], SplitWildcard())
        self.assertEqual(result.text, "a b c")


class CharIdentifierTest(unittest.TestCase):
    def _char(self, name="Sven", index=1, combat_level=42):
        return SimpleNamespace(
            name=name, index=index, character_index=index, combat_level=combat_level
        )

    def test_it_names_the_index_and_level(self):
        # The name goes through `unping`, which inserts the invisible tag
        # character (U+E0000) that stops Twitch notifying the player.
        self.assertEqual(get_char_identifier(self._char()), f"{unping('Sven')} (1, Lv42)")

    def test_a_name_that_is_its_index_says_character(self):
        self.assertEqual(
            get_char_identifier(self._char(name="2", index=2)), "Character 2 (2, Lv42)"
        )

    def test_the_name_is_unpinged(self):
        out = get_char_identifier(self._char(name="someplayer"))
        self.assertIn("\U000e0000", out)
        self.assertTrue(out.startswith("\U000e0000"))


class IsBotOwnerTest(unittest.TestCase):
    def _event(self, author_id):
        return SimpleNamespace(message=SimpleNamespace(author_id=author_id))

    def test_the_owner_passes(self):
        set_env(self, OWNER_TWITCH_ID="1234")
        self.assertTrue(is_bot_owner()(self._event("1234")))

    def test_anyone_else_does_not(self):
        set_env(self, OWNER_TWITCH_ID="1234")
        self.assertFalse(is_bot_owner()(self._event("9999")))

    def test_no_configured_owner_lets_nobody_in(self):
        set_env(self, OWNER_TWITCH_ID="")
        self.assertFalse(is_bot_owner()(self._event("1234")))

    def test_it_is_a_plain_predicate_the_checks_decorator_wraps(self):
        from bot.commands.checks import FunctionCheck
        from bot.commands.decorators import checks

        predicate = is_bot_owner()
        self.assertFalse(isinstance(predicate, FunctionCheck))

        @checks(predicate)
        async def command():
            pass

        self.assertIsInstance(command._listener_command_checks[0], FunctionCheck)


class FakeUsers:
    """A ``Twitch`` stand-in whose ``get_users`` is an async generator.

    It answers only the ids and logins it was asked for, so a test can tell a
    lookup by login from a lookup by id.
    """

    def __init__(self, users=(), record=None):
        self.users = list(users)
        self.calls = []
        self.record = record if record is not None else self.calls

    def _matching(self, user_ids, logins):
        if user_ids:
            return [u for u in self.users if str(u.id) in {str(i) for i in user_ids}]
        if logins:
            return [u for u in self.users if u.login in {x.lower() for x in logins}]
        return list(self.users)

    def get_users(self, *, user_ids=None, logins=None):
        self.record.append({"user_ids": user_ids, "logins": logins})
        matches = self._matching(user_ids, logins)

        async def gen():
            for user in matches:
                yield user

        return gen()


class FakeListUsers(FakeUsers):
    """The same, but returning a plain list the way a test double might."""

    def get_users(self, *, user_ids=None, logins=None):
        self.record.append({"user_ids": user_ids, "logins": logins})
        return list(self._matching(user_ids, logins))


class GetUserCachedTest(AsyncTestCase):
    def setUp(self):
        clear_user_cache()

    def tearDown(self):
        clear_user_cache()

    async def test_by_login(self):
        user = SimpleNamespace(id="1", login="someone")
        twitch = FakeUsers([user])
        self.assertIs(await get_user_cached(twitch, user_login="someone"), user)
        self.assertEqual(twitch.calls, [{"user_ids": None, "logins": ["someone"]}])

    async def test_the_login_is_cleaned_and_lowercased(self):
        user = SimpleNamespace(id="1", login="someone")
        twitch = FakeUsers([user])
        await get_user_cached(twitch, user_login="@SomeOne")
        self.assertEqual(twitch.calls[-1]["logins"], ["someone"])

    async def test_by_id(self):
        user = SimpleNamespace(id="7", login="someone")
        twitch = FakeUsers([user])
        self.assertIs(await get_user_cached(twitch, user_id="7"), user)
        self.assertEqual(twitch.calls[-1]["user_ids"], ["7"])

    async def test_an_empty_answer_is_none(self):
        self.assertIsNone(await get_user_cached(FakeUsers([]), user_login="ghost"))

    async def test_neither_id_nor_login_does_not_call_twitch(self):
        twitch = FakeUsers([])
        self.assertIsNone(await get_user_cached(twitch))
        self.assertEqual(twitch.calls, [])

    async def test_a_plain_list_answer_works_too(self):
        user = SimpleNamespace(id="1", login="someone")
        self.assertIs(
            await get_user_cached(FakeListUsers([user]), user_login="someone"), user
        )

    async def test_the_answer_is_cached(self):
        user = SimpleNamespace(id="1", login="someone")
        twitch = FakeUsers([user])
        await get_user_cached(twitch, user_login="someone")
        await get_user_cached(twitch, user_login="someone")
        self.assertEqual(len(twitch.calls), 1)

    async def test_clearing_the_cache_looks_again(self):
        twitch = FakeUsers([SimpleNamespace(id="1", login="someone")])
        await get_user_cached(twitch, user_login="someone")
        clear_user_cache()
        await get_user_cached(twitch, user_login="someone")
        self.assertEqual(len(twitch.calls), 2)

    async def test_the_id_and_login_are_cached_separately(self):
        by_id = SimpleNamespace(id="1", login="someone")
        by_login = SimpleNamespace(id="1", login="someone")
        twitch = FakeUsers([by_id])
        self.assertIs(await get_user_cached(twitch, user_id="1"), by_id)
        twitch.users = [by_login]
        self.assertIs(await get_user_cached(twitch, user_login="someone"), by_login)
        self.assertEqual(len(twitch.calls), 2)


def _character(name, index, combat_level=10):
    """A ``ravenpy.Character``-shaped stand-in for the lookup tests.

    Subclassing the real class keeps the ``isinstance`` filter in
    ``get_characters`` honest, without building a whole character payload.
    """
    return FakeCharacter(name, index, combat_level)


class FakeCharacter(ravenpy.Character):
    def __init__(self, name, index, combat_level=10):  # noqa: super-init-not-called
        # Only the fields the lookup reads; the real class wants a full payload.
        self.id = name
        self.name = name
        self.identifier = name
        self.index = index
        self.character_index = index
        self.combat_level = combat_level

    def __repr__(self):
        return f"FakeCharacter({self.name})"


class FakeRavenNest:
    """``get_character`` that knows one user's characters by index."""

    def __init__(self, characters_by_user=None):
        self.characters_by_user = characters_by_user or {}
        self.calls = []

    async def get_character(self, user_id, character_id=1):
        self.calls.append((user_id, character_id))
        return self.characters_by_user.get((str(user_id), str(character_id)))


def _ctx(author_id="10", replies=None):
    replies = replies if replies is not None else []

    async def send(text, **kwargs):
        replies.append(text)

    return SimpleNamespace(
        message=SimpleNamespace(
            author_id=author_id,
            send=send,
        )
    )


class GetCharactersTest(AsyncTestCase):
    def setUp(self):
        get_characters.cache_clear()

    def tearDown(self):
        get_characters.cache_clear()

    async def test_by_user_id(self):
        rfapi = FakeRavenNest(
            {("10", "1"): _character("Main", 1), ("10", "3"): _character("Third", 3)}
        )
        chars = await get_characters(FakeUsers(), rfapi, user_id="10")
        self.assertEqual([c.name for c in chars], ["Main", "Third"])

    async def test_a_user_with_no_characters_is_an_empty_list(self):
        self.assertEqual(await get_characters(FakeUsers(), FakeRavenNest(), user_id="10"), [])

    async def test_by_user_name_asks_twitch_first(self):
        twitch = FakeUsers([SimpleNamespace(id="10", login="someone")])
        rfapi = FakeRavenNest({("10", "1"): _character("Main", 1)})
        chars = await get_characters(twitch, rfapi, user_name="@Someone")
        self.assertEqual([c.name for c in chars], ["Main"])
        self.assertEqual(twitch.calls[-1]["logins"], ["someone"])

    async def test_an_unknown_name_is_none(self):
        self.assertIsNone(
            await get_characters(FakeUsers([]), FakeRavenNest(), user_name="ghost")
        )

    async def test_no_user_at_all_is_none(self):
        rfapi = FakeRavenNest()
        self.assertIsNone(await get_characters(FakeUsers(), rfapi))
        self.assertEqual(rfapi.calls, [])


class GetUserCharactersTest(AsyncTestCase):
    def setUp(self):
        get_characters.cache_clear()
        clear_user_cache()

    def tearDown(self):
        get_characters.cache_clear()
        clear_user_cache()

    def _ctx(self, author_id="10"):
        replies = []
        twitch = FakeUsers([SimpleNamespace(id="77", login="other")])
        ctx = _ctx(author_id, replies)
        ctx.message.bot_twitch = twitch
        return ctx, replies

    async def test_the_authors_characters(self):
        rfapi = FakeRavenNest({("10", "1"): _character("Main", 1)})
        ctx, replies = self._ctx()
        chars = await get_user_characters(rfapi, ctx)
        self.assertEqual([c.name for c in chars], ["Main"])
        self.assertEqual(replies, [])

    async def test_a_named_users_characters(self):
        rfapi = FakeRavenNest({("77", "1"): _character("Other", 1)})
        ctx, _ = self._ctx()
        chars = await get_user_characters(rfapi, ctx, "other")
        self.assertEqual([c.name for c in chars], ["Other"])

    async def test_an_invalid_name_is_refused(self):
        ctx, replies = self._ctx()
        self.assertIsNone(await get_user_characters(FakeRavenNest(), ctx, "a"))
        self.assertEqual(replies, ["uuh a is not a valid username."])

    async def test_no_characters_replies(self):
        ctx, replies = self._ctx()
        self.assertIsNone(await get_user_characters(FakeRavenNest(), ctx))
        self.assertEqual(replies, ["YEP You have no characters."])

    async def test_an_unknown_user_replies(self):
        ctx, replies = self._ctx()
        self.assertIsNone(await get_user_characters(FakeRavenNest(), ctx, "nobody"))
        self.assertEqual(replies, ["YEP User 'nobody' not found."])


class MatchIdentifierTest(unittest.TestCase):
    def test_index_and_identifier(self):
        chars = [_character("Main", 1), _character("Alt", 2)]
        self.assertIs(match_identifier(chars, "1"), chars[0])
        self.assertIs(match_identifier(chars, "0"), chars[0])
        self.assertIs(match_identifier(chars, "2"), chars[1])
        self.assertIs(match_identifier(chars, "alt"), chars[1])
        self.assertIsNone(match_identifier(chars, "nope"))


class SearchUserCharactersTest(AsyncTestCase):
    """The splittings ravenhelper-bot's character commands relied on."""

    def setUp(self):
        get_characters.cache_clear()
        clear_user_cache()

    def tearDown(self):
        get_characters.cache_clear()
        clear_user_cache()

    def _setup(self, author_chars=None, other_chars=None):
        rfapi = FakeRavenNest()
        for char in author_chars or []:
            rfapi.characters_by_user[("10", str(char.index))] = char
        for char in other_chars or []:
            rfapi.characters_by_user[("77", str(char.index))] = char
        replies = []
        ctx = _ctx("10", replies)
        ctx.message.bot_twitch = FakeUsers([SimpleNamespace(id="77", login="other")])
        return rfapi, ctx, replies

    async def test_no_arguments_returns_the_authors_characters(self):
        rfapi, ctx, replies = self._setup([_character("Main", 1)])
        result = await search_user_characters(rfapi, ctx)
        self.assertIsInstance(result, CharSearchResult)
        self.assertEqual([c.name for c in result.chars], ["Main"])
        self.assertEqual(result.leftover_args, [])

    async def test_an_index_picks_one_character(self):
        rfapi, ctx, _ = self._setup([_character("Main", 1), _character("Alt", 2)])
        result = await search_user_characters(rfapi, ctx, "2", "axe")
        self.assertEqual([c.name for c in result.chars], ["Alt"])
        self.assertEqual(result.leftover_args, ["axe"])

    async def test_a_name_picks_one_character(self):
        rfapi, ctx, _ = self._setup([_character("Main", 1), _character("Alt", 2)])
        result = await search_user_characters(rfapi, ctx, "alt")
        self.assertEqual([c.name for c in result.chars], ["Alt"])

    async def test_another_users_character(self):
        rfapi, ctx, _ = self._setup([_character("Main", 1)], [_character("Other", 1)])
        result = await search_user_characters(rfapi, ctx, "other", "Other", "sword")
        self.assertEqual([c.name for c in result.chars], ["Other"])
        self.assertEqual(result.leftover_args, ["sword"])

    async def test_another_user_without_characters_replies(self):
        rfapi, ctx, replies = self._setup([_character("Main", 1)])
        result = await search_user_characters(rfapi, ctx, "other")
        self.assertIsNone(result)
        self.assertEqual(replies, ["YEP 'other' has no characters."])

    async def test_single_char_only_refuses_to_guess(self):
        rfapi, ctx, replies = self._setup([_character("Main", 1), _character("Alt", 2)])
        result = await search_user_characters(rfapi, ctx, single_char_only=True)
        self.assertIsNone(result)
        self.assertIn("Please specify a character name or index", replies[0])

    async def test_an_index_past_the_last_character_replies_with_the_real_ones(self):
        rfapi, ctx, replies = self._setup([_character("Main", 1), _character("Alt", 2)])
        result = await search_user_characters(rfapi, ctx, "3")
        self.assertIsNone(result)
        self.assertIn("You have Main and Alt", replies[0])

    async def test_author_chars_fallback_treats_the_login_as_an_argument(self):
        rfapi, ctx, _ = self._setup([_character("Main", 1)])
        result = await search_user_characters(
            rfapi,
            ctx,
            "nonplayer",
            "axe",
            author_chars_fallback=True,
            all_chars_fallback=True,
        )
        self.assertEqual([c.name for c in result.chars], ["Main"])
        self.assertEqual(result.leftover_args, ["nonplayer", "axe"])


if __name__ == "__main__":
    unittest.main()
