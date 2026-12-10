"""Run with: python -m unittest tests.test_ai_help_compute_idioms

Python idioms the `compute` script language accepts because models write them (taken from
failed calls in the `!ask` logs), the limits that still hold around each one, and the
shorter worker timeout with its hint.
"""

from __future__ import annotations

import dataclasses
import textwrap
import time
import unittest

from bot.ai_help.scripting import lang
from bot.ai_help.scripting.pool import DEFAULT_TIMEOUT_SECONDS, ComputeError, ComputePool, game_data
from bot.config import Settings
from tests.async_case import AsyncTestCase


def run(text: str, results: dict | None = None) -> lang.ScriptResult:
    """Runs a script in this process with the in-process limits."""
    return lang.run_script(textwrap.dedent(text), results)


class IdiomCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = game_data()
        lang.set_game_data(data.get("exp_for_level"), data.get("item_values"))

    def ev(self, text: str, results: dict | None = None):
        return run(text, results).value

    def printed(self, text: str) -> str:
        return run(text).printed

    def refused(self, *texts: str, match: str | None = None):
        for text in texts:
            with self.subTest(text=text[:60]):
                if match is None:
                    with self.assertRaises(lang.ScriptError):
                        run(text)
                else:
                    with self.assertRaisesRegex(lang.ScriptError, match):
                        run(text)


class BoolArithmeticTests(IdiomCase):
    def test_bools_count_as_numbers(self):
        self.assertEqual(self.ev("kills = 0\nkills += (2 < 3)\nkills += False\nkills"), 1)
        self.assertEqual(self.ev("True + True"), 2)
        self.assertEqual(self.ev("sum(x > 0 for x in [1, -1, 2])"), 2)
        self.assertEqual(self.ev("-True"), -1)
        self.assertEqual(self.ev("ok = True\n10 * ok"), 10)
        self.assertEqual(self.ev("abs(False)"), 0)
        self.assertEqual(self.ev("statistics.mean([True, False, True, True])"), 0.75)

    def test_bitwise_on_bools_stays_bool(self):
        self.assertIs(self.ev("True | False"), True)
        self.assertIs(self.ev("True & False"), False)
        self.assertEqual(self.ev("True ^ 3"), 2)

    def test_logged_monte_carlo_counter(self):
        # 2026-12-08 195838_research: `c += ok` where ok is a bool
        out = self.ev("""
            random.seed(1)
            c = 0
            for _ in range(200):
                ok = False
                if random.random() < 0.5:
                    ok = True
                c += ok
            c
        """)
        self.assertTrue(0 < out < 200)

    def test_non_numbers_still_refused(self):
        self.refused("'a' - 1", "None + 1", "{} * 2", match="Arithmetic only works on numbers")
        self.refused("1.5 | 2", "'a' & 1", match="only works on integers")


class SetOperationTests(IdiomCase):
    def test_operators_on_sets(self):
        self.assertEqual(self.ev("sorted(set([1, 2, 3, 3]) - set([2]))"), [1, 3])
        self.assertEqual(self.ev("set([1, 2]) | set([2, 3])"), [1, 2, 3])
        self.assertEqual(self.ev("set([1, 2, 3]) & set([3, 2, 9])"), [2, 3])
        self.assertEqual(self.ev("set([1, 2]) ^ set([2, 3])"), [1, 3])
        self.assertEqual(self.ev("{1, 2} - {2}"), [1])
        self.assertEqual(self.ev("s = {1, 2, 3}\ns -= {1}\ns |= {9}\ns"), [2, 3, 9])
        # Items that are tuples (lists) work too
        self.assertEqual(self.ev("set([(1, 'a'), (2, 'b')]) - set([[1, 'a']])"), [(2, "b")])

    def test_set_methods(self):
        self.assertEqual(self.ev("seen = set()\nfor x in [3, 1, 3, 2, 1]:\n    seen.add(x)\nseen"), [3, 1, 2])
        self.assertEqual(self.ev("s = {1, 2}\ns.discard(2)\ns.discard(7)\ns"), [1])
        self.assertEqual(self.ev("{1, 2}.union([2, 3], [4])"), [1, 2, 3, 4])
        self.assertEqual(self.ev("{1, 2, 3}.intersection([2, 3, 4])"), [2, 3])
        self.assertEqual(self.ev("{1, 2, 3}.difference([2])"), [1, 3])
        self.assertEqual(self.ev("[{1}.issubset([1, 2]), {1, 5}.issubset([1, 2]), {1, 2}.issuperset([2])]"),
                         [True, False, True])

    def test_logged_set_difference(self):
        # 2026-12-08 025525_research: comparing two dicts' keys as sets
        out = self.ev("""
            code = {"Ghoul": 15, "Mummy": 20}
            live = {"Mummy": 20, "Ghost Pet": 5, "Ghoul": 15}
            {"old_only": sorted(set(live) - set(code)), "both": sorted(set(live) & set(code)),
             "names": sorted(set(live) | set(code))}
        """)
        self.assertEqual(out, {"old_only": ["Ghost Pet"], "both": ["Ghoul", "Mummy"],
                               "names": ["Ghost Pet", "Ghoul", "Mummy"]})

    def test_limits_hold(self):
        self.refused("set([[[1]]]) | set([1])", match="Dict keys and set items")
        self.refused("[1] - 1", "[1] | 'a'")
        # Each side may be a full list, but the union can't outgrow the list limit
        self.refused("list(range(100000)) | list(range(100000, 200000))", match="List too long")


class ListRepetitionTests(IdiomCase):
    def test_repeats(self):
        self.assertEqual(self.ev("[20] * 5"), [20] * 5)
        self.assertEqual(self.ev("3 * [0]"), [0, 0, 0])
        self.assertEqual(self.ev("['Perfect Ruby'] * 2 + ['x']"), ["Perfect Ruby", "Perfect Ruby", "x"])
        self.assertEqual(self.ev("[1, 2] * 0"), [])
        self.assertEqual(self.ev("[1] * -3"), [])
        self.assertEqual(self.ev("dp = [0] * 5\ndp[2] += 1\ndp"), [0, 0, 1, 0, 0])
        self.assertEqual(self.ev("xs = [1]\nxs *= 3\nxs"), [1, 1, 1])
        self.assertEqual(self.ev("[0.0] * (100 + 1)")[-1], 0.0)

    def test_limits_hold(self):
        self.refused("[1] * 100001", "[1, 2] * 50001", "[0] * 10 ** 12", match="List too long")
        # Shared rows weigh as much as copies would
        self.refused("[[0] * 1000] * 300", "[['x' * 9000] * 10] * 10000", match="Value too large")
        self.refused("[1] * 1.5", "[1] * 'a'", "[1] * [2]", "[1] * True", match="repeated by an integer")
        self.refused("'ab' * 6000", match="String too long")

    def test_repeats_are_charged_to_the_op_budget(self):
        self.refused("for i in range(2000):\n    xs = [0] * 100000", match="too much work")


class DictKeywordTests(IdiomCase):
    def test_dict_keywords(self):
        self.assertEqual(self.ev("dict(name='ana', dmg=10)"), {"name": "ana", "dmg": 10})
        self.assertEqual(self.ev("dict([['a', 1]], b=2)"), {"a": 1, "b": 2})
        self.assertEqual(self.ev("dict({'a': 1}, a=3)"), {"a": 3})
        # A keyword named like a parameter is still just a key
        self.assertEqual(self.ev("dict(xs=1, args=2)"), {"xs": 1, "args": 2})
        self.assertEqual(self.ev("d = {'a': 1}\nd.update(b=2, c=3)\nd.update({'d': 4}, e=5)\nd"),
                         {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5})
        self.assertEqual(self.ev("collections.OrderedDict(a=1)"), {"a": 1})

    def test_logged_rows(self):
        # 2026-12-10 012917_ask: a dict of dict(...) rows
        out = self.ev("""
            towns = {
             "abrokecube": dict(chars=193, sumlvl=61755, gates30=2326),
             "dwarfedcube": dict(chars=53, sumlvl=2645, gates30=309),
            }
            sum(d["chars"] for d in towns.values())
        """)
        self.assertEqual(out, 246)

    def test_fromkeys(self):
        self.assertEqual(self.ev("dict.fromkeys(['b', 'a', 'b'])"), {"b": None, "a": None})
        self.assertEqual(self.ev("sorted(dict.fromkeys(['x', 'y'] + ['y', 'z']))"), ["x", "y", "z"])
        self.assertEqual(self.ev("dict.fromkeys('ab', 0)"), {"a": 0, "b": 0})

    def test_limits_hold(self):
        self.refused("dict(**{'a': 1})", match=r"\*\*kwargs")
        self.refused("dict([1], [2])", match="at most one positional")
        self.refused("dict(a='x' * 9000, b=[['y' * 800] * 100] * 100)")
        self.refused("dict.fromkeys(range(100000))", match="Value too large")
        self.refused("dict.keys", "dict.mro()", "dict.__class__", "str.fromkeys('a')")


class TupleKeyTests(IdiomCase):
    def test_tuple_keys(self):
        self.assertEqual(self.ev("d = {}\nd[('ana', 'mining')] = 3\nd[('ana', 'mining')] + d[['ana', 'mining']]"), 6)
        self.assertEqual(self.ev("d = {(1, 'a'): 2}\n[(1, 'a') in d, [1, 'a'] in d, (1, 'b') in d]"),
                         [True, True, False])
        self.assertEqual(self.ev("d = {(1, 2): 'x'}\nk = list(d)[0]\n[k == (1, 2), k == [1, 2], k[0], len(k)]"),
                         [True, True, 1, 2])
        self.assertEqual(self.ev("d = {('b', 1): 1, ('a', 2): 2}\nsorted(d)"), [("a", 2), ("b", 1)])
        self.assertEqual(self.ev("d = {(1, 2): 3}\n[k + [9] for k in d]"), [[1, 2, 9]])
        self.assertEqual(self.ev("isinstance(list({(1, 2): 0})[0], list)"), True)

    def test_logged_unpacking_loop(self):
        # 2026-12-10 013842_data: gains keyed by (player, stat), then unpacked
        out = self.ev("""
            gain = {}
            for s in r1["series"]:
                gain[(s["labels"]["player_name"], s["labels"]["stat"])] = s["value"]
            trained = {"ana": "mining", "bob": "magic"}
            best = {}
            for (n, st), v in gain.items():
                if trained.get(n) == st:
                    best[n] = v
            best
        """, {"r1": {"series": [
            {"labels": {"player_name": "ana", "stat": "mining"}, "value": 5},
            {"labels": {"player_name": "ana", "stat": "attack"}, "value": 1},
            {"labels": {"player_name": "bob", "stat": "magic"}, "value": 7},
        ]}})
        self.assertEqual(out, {"ana": 5, "bob": 7})

    def test_counter_and_sets_of_tuples(self):
        self.assertEqual(self.ev("collections.Counter([('a', 1), ['a', 1], ('b', 2)])"), {("a", 1): 2, ("b", 2): 1})
        self.assertEqual(self.ev("set([(1, 2), [1, 2], (3, 4)])"), [(1, 2), (3, 4)])
        self.assertEqual(self.ev("dict([[(1, 2), 'x']])"), {(1, 2): "x"})

    def test_output_and_json(self):
        out = lang.format_output(run("{('ana', 1): 2}"))
        self.assertEqual(out["result"], "{('ana', 1): 2}")
        self.refused("json.dumps({(1, 2): 3})", match="TypeError")
        self.assertEqual(self.ev("try:\n    json.dumps({(1, 2): 3})\nexcept TypeError:\n    x = 'caught'\nx"),
                         "caught")

    def test_limits_hold(self):
        self.refused("{[[1]]: 2}", "{[{'a': 1}]: 2}", "d = {}\nd[list(range(65))] = 1",
                     match="Dict keys and set items")
        self.assertEqual(self.ev("d = {}\nd[list(range(64))] = 1\nlen(d)"), 1)


class FormatSpecTests(IdiomCase):
    def test_width_then_grouping(self):
        self.assertEqual(self.ev("f'{1234567:>9,}'"), "1,234,567")
        self.assertEqual(self.ev("f'{1234567:>11,}'"), "  1,234,567")
        self.assertEqual(self.ev("f'{1234.5:>8,.0f}'"), "   1,234")
        self.assertEqual(self.ev("f'{1234567:_}'"), "1_234_567")
        self.assertEqual(self.ev("f'{5:05d}'"), "00005")
        self.assertEqual(self.ev("f'{-0.0001:z.1f}'"), "0.0")
        self.assertEqual(self.ev("'{:>9,}|{x:<6,.1f}|'.format(1234, x=2.25)"), "    1,234|2.2   |")

    def test_limits_hold(self):
        self.refused("f'{1:>101,}'", "f'{1:1000,}'", match="not allowed")
        self.refused("f'{1.5:,.21f}'", match="precision")
        self.refused("f'{1:,9}'")  # Python's order is width, then grouping
        self.refused("f'{1:x}'", "f'{1:>9,b}'", match="not allowed")


class DatetimeTests(IdiomCase):
    def test_logged_timezone_shift(self):
        # 2026-12-08 064706_ask
        out = self.ev("""
            from datetime import datetime, timedelta
            cst = datetime(2026, 12, 8, 2, 0)
            utc = cst + timedelta(hours=6)
            utc.strftime('%I:%M %p UTC').lstrip('0')
        """)
        self.assertEqual(out, "8:00 AM UTC")

    def test_logged_iso_points(self):
        # 2026-12-10 012711_data: hourly rates from ISO timestamps
        out = self.ev("""
            from datetime import datetime
            points = [["2026-12-10T00:00:00Z", 100], ["2026-12-10T00:30:00Z", 400]]
            (t0, v0), (t1, v1) = points
            h0 = datetime.fromisoformat(t0.replace('Z', '+00:00'))
            h1 = datetime.fromisoformat(t1)
            hrs = (h1 - h0).total_seconds() / 3600
            [h0.hour, h1.minute, round((v1 - v0) / hrs)]
        """)
        self.assertEqual(out, [0, 30, 600])

    def test_module_forms(self):
        self.assertEqual(self.ev("import datetime\ndatetime.datetime(2026, 1, 1).weekday()"), 3)
        self.assertEqual(self.ev("import datetime as dt\ndt.date(2026, 12, 25).isoformat()"), "2026-12-25")
        self.assertEqual(self.ev("(datetime.date(2026, 12, 25) - datetime.date(2026, 12, 9)).days"), 16)
        self.assertEqual(self.ev("from datetime import timezone\ntimezone.utc == datetime.UTC"), True)
        self.assertEqual(self.ev("datetime.timezone.utc"), lang.timezone.utc)

    def test_values_and_arithmetic(self):
        self.assertEqual(self.ev("from datetime import datetime\ndatetime(2026, 1, 1).timestamp()"), 1767225600.0)
        self.assertEqual(self.ev("from datetime import datetime\ndatetime(2026, 1, 1) == datetime.fromtimestamp(1767225600)"),
                         True)
        self.assertEqual(self.ev("from datetime import datetime\nstr(datetime.fromisoformat('2026-12-09T10:00:00Z'))"),
                         "2026-12-09 10:00:00+00:00")
        self.assertEqual(self.ev("from datetime import timedelta\nstr(timedelta(days=1) * 3 - timedelta(hours=1))"),
                         "2 days, 23:00:00")
        self.assertEqual(self.ev("from datetime import timedelta\n(-timedelta(hours=2)).total_seconds()"), -7200.0)
        self.assertEqual(self.ev("from datetime import timedelta\nabs(timedelta(hours=-2)) / timedelta(minutes=30)"), 4.0)
        self.assertEqual(self.ev("from datetime import timedelta\nsum([timedelta(hours=1)] * 3, timedelta()).seconds"),
                         10800)
        self.assertEqual(self.ev("from datetime import datetime\nf'{datetime(2026, 3, 4, 5, 6):%Y-%m-%d %H:%M}'"),
                         "2026-03-04 05:06")
        self.assertEqual(self.ev("from datetime import datetime\ndatetime.strptime('09/12/26 14:05', '%d/%m/%y %H:%M').month"),
                         12)
        self.assertEqual(self.ev("from datetime import datetime\ndatetime(2026, 1, 31).replace(day=1, hour=5).isoformat()"),
                         "2026-01-01T05:00:00")
        self.assertEqual(self.ev("from datetime import datetime, timezone, timedelta\n"
                                 "datetime(2026, 1, 1, 12).astimezone(timezone(timedelta(hours=-6))).hour"), 6)
        self.assertEqual(self.ev("from datetime import datetime\n"
                                 "d = {datetime(2026, 1, 1).date(): 1}\nlen(d)"), 1)
        self.assertEqual(self.ev("from datetime import datetime\nsorted([datetime(2026, 1, 2), datetime(2026, 1, 1)])[0].day"),
                         1)

    def test_now_is_utc(self):
        now = self.ev("from datetime import datetime\ndatetime.now().timestamp()")
        self.assertAlmostEqual(now, time.time(), delta=5)
        self.assertAlmostEqual(self.ev("datetime.datetime.utcnow().timestamp()"), time.time(), delta=5)
        self.assertEqual(self.ev("from datetime import datetime, timezone\ndatetime.now(timezone.utc).tzinfo"),
                         lang.timezone.utc)

    def test_errors_scripts_can_catch(self):
        self.assertEqual(self.ev("""
            from datetime import datetime, timedelta
            out = []
            for f in [lambda: datetime.max + timedelta(days=1), lambda: datetime(2026, 13, 1),
                      lambda: datetime.fromisoformat('nope'), lambda: timedelta(days=10 ** 10)]:
                try:
                    f()
                except (OverflowError, ValueError):
                    out.append('caught')
            out
        """), ["caught"] * 4)
        self.refused("from datetime import datetime\ndatetime(2026, 1, 1) - 5", match="TypeError")
        self.refused("from datetime import datetime, timezone\n"
                     "datetime(2026, 1, 1) < datetime(2026, 1, 1, tzinfo=timezone.utc)", match="TypeError")

    def test_limits_hold(self):
        bad_formats = ("%999999Y", "%-d", "%10H", "%E", "%%%")
        for fmt in bad_formats:
            self.refused(f"import datetime\ndatetime.datetime(2026, 1, 1).strftime('{fmt}')", match="Time format")
        self.refused("import datetime\ndatetime.datetime(2026, 1, 1).strftime('%Y' * 201)", match="Time format")
        self.refused("import datetime\nd = datetime.datetime(2026, 1, 1)\nf'{d:%-d}'", match="Time format")
        self.refused("import datetime\ndatetime.datetime.strptime('1', '%10Y')", match="Time format")
        self.refused(
            "import datetime\ndatetime.datetime(2026, 1, 1).foo",
            "import datetime\ndatetime.datetime(2026, 1, 1).ctime()",
            "import datetime\ndatetime.datetime.now().tzname()",
            "import datetime\ndatetime.datetime.combine",
            "import datetime\ndatetime.timedelta(1).resolution",
            "import datetime\ndatetime.datetime(2026, 1, 1).astimezone()",
            "import datetime\ndatetime.datetime.now('America/Chicago')",
            "import datetime\ndatetime.datetime(2026, 1, 1, tzinfo='UTC')",
            "import datetime\ndatetime.datetime(2026, 1, 1).__class__",
            "import datetime\ndatetime.timezone(5)",
            "import datetime\ndatetime.timedelta(math.inf)",
            "import datetime\ndatetime.datetime(2026.5, 1, 1)",
            "import datetime\ndatetime.datetime.fromisoformat('2026-01-01' + '0' * 100)",
            "datetime.now()",
            "datetime = 5",
        )

    def test_datetime_module_hint(self):
        self.refused("datetime.now()", match=r"from datetime import datetime")


class ImportAliasTests(IdiomCase):
    def test_aliases(self):
        self.assertEqual(self.ev("import statistics as st\nst.mean([1, 2, 3])"), 2)
        self.assertEqual(self.ev("import math as m\nm.pi == math.pi"), True)
        self.assertEqual(self.ev("import itertools as it, random\nlen(it.combinations([1, 2, 3], 2))"), 3)
        self.assertEqual(self.ev("import statistics as st\nf = st.median\nf([3, 1, 2])"), 2)
        self.assertEqual(self.ev("from collections import Counter as C\nC('aab')"), {"a": 2, "b": 1})
        self.assertEqual(self.ev("import json as j\nj.loads('[1]')"), [1])
        # A module alias isn't a variable in the result
        self.assertEqual(self.ev("import math as m\nx = m.floor(2.5)"), {"x": 2})

    def test_logged_statistics_alias(self):
        # 2026-12-10 022307_ask
        out = self.ev("""
            import statistics as st
            mang = [("ana", 98, 632923, 8), ("bob", 97, 622321, 8)]
            [round(st.mean([x[2] for x in mang])), round(st.median([x[3] for x in mang]))]
        """)
        self.assertEqual(out, [627622, 8])

    def test_limits_hold(self):
        self.refused("import os as o", "import random as math", "import math as _m", "import math as print")
        self.refused("import statistics as st\nst.secret([1])", match="statistics.secret is not available")
        self.refused("import math as m\nm.__dict__")


class DefaultDictTests(IdiomCase):
    def test_defaultdict(self):
        self.assertEqual(self.ev("""
            from collections import defaultdict
            byhour = defaultdict(list)
            for t, v in [["01", 5], ["02", 6], ["01", 7]]:
                byhour[t].append(v)
            byhour
        """), {"01": [5, 7], "02": [6]})
        self.assertEqual(self.ev("d = collections.defaultdict(int)\nfor w in 'abca':\n    d[w] += 1\nd"),
                         {"a": 2, "b": 1, "c": 1})
        self.assertEqual(self.ev("d = collections.defaultdict(lambda: 5)\nd['x'] * 2"), 10)
        self.assertEqual(self.ev("d = collections.defaultdict(float)\nd[(1, 2)] += 0.5\nd"), {(1, 2): 0.5})
        self.assertEqual(self.ev("d = collections.defaultdict(set)\nd['a'].add(1)\nd['a'].add(1)\nd"), {"a": [1]})
        self.assertEqual(self.ev("d = collections.defaultdict(dict)\nd['a']['b'] = 1\nd"), {"a": {"b": 1}})
        # .get() and `in` don't add keys, as in Python
        self.assertEqual(self.ev("d = collections.defaultdict(list)\n[d.get('a'), 'a' in d, len(d)]"), [None, False, 0])
        self.assertEqual(self.ev("d = collections.defaultdict(None)\ntry:\n    d['a']\nexcept KeyError:\n    x = 1\nx"),
                         1)
        self.assertEqual(self.ev("d = collections.defaultdict(int)\nd['a'] += 1\nd.items()"), [["a", 1]])

    def test_results_are_copied(self):
        # Scripts get their own copy of a result; a defaultdict they build is theirs alone
        self.assertEqual(self.ev("d = collections.defaultdict(int)\nd[r1['k']] += 1\ne = copy.deepcopy(d)\ne['z'] += 1\n"
                                 "[len(d), len(e)]", {"r1": {"k": "a"}}), [1, 2])

    def test_limits_hold(self):
        self.refused("d = collections.defaultdict(int)\nfor i in range(100000):\n    d[i]\nd[-1]",
                     match="List too long")
        self.refused("collections.defaultdict(5)", "collections.defaultdict('list')", match="TypeError")


class SmallerSnagTests(IdiomCase):
    def test_combinations_with_replacement(self):
        self.assertEqual(self.ev("len(itertools.combinations_with_replacement(range(5), 6))"), 210)
        self.assertEqual(self.ev("itertools.combinations_with_replacement('ab', 2)"),
                         [["a", "a"], ["a", "b"], ["b", "b"]])
        self.refused("itertools.combinations_with_replacement(range(100), 10)", match="List too long")

    def test_str_index_and_rfind(self):
        self.assertEqual(self.ev("'a,b,c'.index(',')"), 1)
        self.assertEqual(self.ev("'a,b,c'.rfind(',')"), 3)
        self.refused("'abc'.index('z')", match="ValueError")

    def test_int_and_float_without_arguments(self):
        self.assertEqual(self.ev("[int(), float()]"), [0, 0.0])

    def test_level_errors_name_the_level(self):
        self.refused("game.exp_between(0, 1)", match="Levels go from 1 to 999, not 0")
        self.refused("game.exp_to_next(999)", match="no next level")

    def test_error_messages_name_the_type(self):
        self.refused("'a' - 1", match="not a string")
        self.refused("[1].nope()", match="for a list")


class TimeoutTests(AsyncTestCase):
    def test_default_timeout_is_short(self):
        self.assertEqual(DEFAULT_TIMEOUT_SECONDS, 15)
        pool = ComputePool()
        try:
            self.assertEqual(pool.timeout, 15)
        finally:
            pool.close()
        default = {f.name: f.default for f in dataclasses.fields(Settings)}["ai_help_compute_timeout_seconds"]
        self.assertEqual(default, 15)

    async def test_runaway_script_is_stopped_with_a_hint(self):
        # Starting a worker counts toward the time, so leave a fresh one room to start
        pool = ComputePool(size=1, timeout=2, memory_mb=300, max_waiting=1)
        try:
            started = time.monotonic()
            with self.assertRaisesRegex(ComputeError, r"stopped after 2 seconds\. Use exact math"):
                await pool.run("import random\nn = 0\nwhile True:\n    n += random.random() < 0.5")
            self.assertLess(time.monotonic() - started, 10)
            # The worker is replaced and new idioms work there too, with the worker limits
            self.assertEqual(await pool.run("len(set([1, 2]) | {3}) + True"), {"result": "4"})
            self.assertEqual(await pool.run("len([0] * 1000000)"), {"result": "1000000"})
        finally:
            pool.close()


if __name__ == "__main__":
    unittest.main()
