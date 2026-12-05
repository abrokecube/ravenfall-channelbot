"""Ravenhelper-bot's ``utils/parse_time.py``, under a different module name.

That module's ``parse_time`` turns a duration typed by a viewer (``"1h30m"``,
``"90"``, ``"2 days"``) into seconds. This repo already has a *different*
``parse_time`` in ``utils.utils``, which turns an ISO timestamp from the game's
API into a ``datetime``. To keep both unambiguous the module is
``utils.parse_duration`` here, while the function keeps its original name so
that a ported call site only changes its import path:

    from utils.parse_duration import parse_time

The parsing rules are ravenhelper-bot's, unchanged:

- A single bare number is minutes (``"90"`` is 5400 seconds).
- With several bare numbers, they are read as ``d h m s`` from the left.
- A unit suffix (``s``/``m``/``h``/``d``/``w`` and the long forms) scales that
  term, and units and bare numbers can be mixed.
- ``-1`` means the text didn't parse.
"""

from __future__ import annotations

import re

time_conversions: dict[int, list[str]] = {
    1: ["s", "sec", "secs", "second", "seconds"],
    60: ["m", "min", "mins", "minute", "minutes"],
    60 * 60: ["h", "hour", "hours"],
    60 * 60 * 24: ["d", "day", "days"],
    60 * 60 * 24 * 7: ["w", "week", "weeks"],
}
# What a bare number means, in order, when the text has several of them.
time_pos_stuff_idk: list[int] = [
    1,
    60,
    60 * 60,
    60 * 60 * 24,
]

regex_split_terms = re.compile(r"(\d+\.\d+(?!\.)|\d+)(\D+|)")
time_conversions_expanded: dict[str, int] = {}
for _seconds, _units in time_conversions.items():
    for _unit in _units:
        time_conversions_expanded[_unit] = _seconds


def parse_time(text: str) -> float:
    """Seconds in a duration typed as text, or ``-1`` if it doesn't parse."""
    text = text.strip()
    parse_result = regex_split_terms.findall(text)
    has_alpha = False
    parse_result.reverse()
    seconds = 0.0
    i = 0
    if len(parse_result) == 0:
        return -1
    for result in parse_result:
        num = float(result[0])
        unit = result[1].strip().lower()
        if unit in ["", ".", ";", ":"]:
            if len(parse_result) == 1:
                return 60 * num
            if not has_alpha:
                if i < len(time_pos_stuff_idk):
                    seconds += time_pos_stuff_idk[i] * num
                else:
                    return -1
            else:
                return -1
        else:
            has_alpha = True
            if unit in time_conversions_expanded:
                seconds += time_conversions_expanded[unit] * num
            else:
                return -1
        i += 1
    return seconds


# The same function under a name that says what it parses.
parse_duration = parse_time

__all__ = ["parse_duration", "parse_time", "time_conversions"]
