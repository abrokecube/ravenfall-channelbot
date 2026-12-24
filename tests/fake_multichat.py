"""ravenfall-multichat for tests: the functions of `bot/multichat_command.py` with set answers."""

from typing import Any
from unittest import mock

from bot.helpers.source import MultichatSource

DOWN = {"status": 500, "error": "down"}


class FakeMultichat:
    """Answers with the `data` each read was given. One that got none is down.

    Every read is an `AsyncMock` whose `return_value` can be changed.
    """

    def __init__(
        self, *, characters: Any = None, items: Any = None, coins: Any = None, scrolls: Any = None,
        desync: Any = None, item_counts: Any = None,
    ):
        def read(data: Any) -> mock.AsyncMock:
            return mock.AsyncMock(return_value=DOWN if data is None else {"status": 200, "data": data})

        self.get_char_info = read(characters)
        self.get_char_items = read(items)
        self.get_char_coins = read(coins)
        self.get_scroll_counts = read(scrolls)
        self.get_desync_info = read(desync)
        self.get_total_item_count = read(item_counts)
        self.track_item_use = mock.AsyncMock()
        self.track_coin_use = mock.AsyncMock()


def multichat_source(**answers: Any) -> MultichatSource:
    """The bot's default helper source with a `FakeMultichat` behind it (`source.client`)."""
    return MultichatSource(client=FakeMultichat(**answers))


def scroll_data(**town: int) -> dict[str, dict[str, int]]:
    """`get_scroll_counts`'s data for raid and dungeon scrolls, the same in all towns."""
    counts = {f"{name.capitalize()} Scroll": count for name, count in town.items()}
    return {"channel": counts, "total": counts}
