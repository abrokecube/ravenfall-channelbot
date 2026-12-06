"""A small Python-like script language for the `compute` tool. No Python code runs.

`run_script()` parses the text with `ast` and walks the tree itself. Only plain values
exist (numbers, strings, True/False/None, lists, dicts) plus the script's own functions
and the allowlisted builtins and module functions below; nothing reaches a real Python
object's attributes. Every step is charged to an op budget and every value a script
builds is size-checked, so a script can't exhaust memory or run forever even in-process.
The bot runs scripts in worker processes (`worker.py`) with a wall-clock limit on top.

Statements: expressions, `=` (names, tuple unpacking, `d[k]`, `xs[i]`), `+=` and the
other augmented operators, `if`/`elif`/`else`, `for`/`while` (with `else`),
`break`/`continue`/`pass`, `def`/`return`, `lambda`, `try`/`except`/`else`/`finally`,
`raise`, `assert`, `del`, and no-op imports of the modules below.
Refused: `class`, `with`, `global`/`nonlocal`, `yield`, `async`, decorators, walrus,
`*args`/`**kwargs`, names starting with `_`, and every attribute that isn't an
allowlisted module function or method.

`except` only catches the script's own errors (`KeyError`, `ValueError`, ...). The
sandbox's limits and refusals raise `ScriptError`, which no `except` can catch.

This module uses only the standard library: `worker.py` loads it with `python -I`.
"""

from __future__ import annotations

import ast
import bisect
import copy
import functools
import itertools
import json
import math
import operator
import random
import re
import statistics
import string
import textwrap
import time as _time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable


class ScriptError(Exception):
    """The script uses something not allowed, or hit a limit. Scripts can't catch it."""


class ScriptRuntimeError(ScriptError):
    """An error in the script's own logic (a missing key, a bad argument, ...).

    Scripts can catch it with `except`; `kind` is the Python-style error name.
    """

    def __init__(self, kind: str, message: str):
        super().__init__(f"{kind}: {message}" if message else kind)
        self.kind = kind
        self.message = message


@dataclass(frozen=True)
class Limits:
    max_ops: int = 1_000_000
    max_weight: int = 200_000
    max_sequence: int = 100_000
    max_str: int = 10_000
    max_int_bits: int = 100_000
    max_depth: int = 200
    max_printed: int = 20_000


# In-process defaults (tests, `safe_eval`). `worker.py` swaps in `WORKER_LIMITS`, where the
# wall-clock and memory limits are what stop a runaway script.
LIMITS = Limits()
WORKER_LIMITS = Limits(
    max_ops=10**11,
    max_weight=5_000_000,
    max_sequence=1_000_000,
    max_str=100_000,
)

MAX_SCRIPT_CHARS = 8000
MAX_OUTPUT_CHARS = 8_000
MAX_FORMAT_WIDTH = 100
MAX_FORMAT_PRECISION = 20
MAX_STR_WIDTH = 1000

# Exception names a script can raise and catch, with their parent.
_EXC_PARENTS: dict[str, str | None] = {
    "Exception": None,
    "ArithmeticError": "Exception",
    "ZeroDivisionError": "ArithmeticError",
    "OverflowError": "ArithmeticError",
    "LookupError": "Exception",
    "KeyError": "LookupError",
    "IndexError": "LookupError",
    "ValueError": "Exception",
    "TypeError": "Exception",
    "NameError": "Exception",
    "AssertionError": "Exception",
    "StopIteration": "Exception",
    "RuntimeError": "Exception",
}
# Python errors raised inside builtins, turned into ScriptRuntimeError.
_PY_ERRORS = (TypeError, ValueError, OverflowError, ZeroDivisionError, IndexError, KeyError)


def _err(kind: str, message: str) -> ScriptRuntimeError:
    return ScriptRuntimeError(kind, message)


def _as_runtime(e: BaseException) -> ScriptRuntimeError:
    if isinstance(e, ScriptRuntimeError):
        return e
    kind = type(e).__name__
    if kind not in _EXC_PARENTS:
        kind = "ValueError" if isinstance(e, ValueError) else "Exception"
    message = str(e.args[0]) if isinstance(e, KeyError) and e.args else str(e)
    return ScriptRuntimeError(kind, message)


def _is_kind(kind: str, name: str) -> bool:
    current: str | None = kind
    while current is not None:
        if current == name:
            return True
        current = _EXC_PARENTS.get(current)
    return False


_BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    # On integers only (e.g. combining `re` flags); shifts stay refused
    ast.BitOr: operator.or_,
    ast.BitAnd: operator.and_,
    ast.BitXor: operator.xor,
}
_BITWISE = (ast.BitOr, ast.BitAnd, ast.BitXor)
_UNARY_OPS: dict[type, Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Not: operator.not_,
}
_COMPARE_OPS: dict[type, Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}
_CONSTANTS = {"pi": math.pi, "e": math.e, "tau": math.tau, "inf": math.inf, "True": True, "False": False}
_MATH_NAMES = frozenset({
    "floor", "ceil", "sqrt", "isqrt", "log", "log2", "log10", "exp", "sin", "cos", "tan",
    "asin", "acos", "atan", "atan2", "fabs", "trunc", "hypot", "fsum", "prod", "gcd", "lcm",
    "comb", "perm", "factorial", "pow", "degrees", "radians", "copysign", "fmod", "isclose",
})
_RESULT_NAME = re.compile(r"r[1-9][0-9]{0,5}")
# An f-string format spec: [[fill]align][sign][,|_][width][.precision][type]
_FORMAT_SPEC = re.compile(r"(?:.?[<>^=])?[+\- ]?[,_]?([0-9]{1,3})?(?:\.([0-9]{1,2}))?[feEgd%s]?", re.DOTALL)
_SCALARS = (str, int, float, bool, type(None))
_TYPE_NAMES = {"int": int, "float": float, "str": str, "list": list, "dict": dict, "bool": bool}

_RNG = random.Random()
# Each run starts from a fresh seed, reported in the output when the script drew a random
# number, so a run can be repeated with `random.seed(n)`. Workers run many scripts, so a
# script's seed never carries over to the next.
_RANDOM: dict[str, Any] = {"seed": None, "used": False}


def _reset_random() -> None:
    seed = random.SystemRandom().getrandbits(32)
    _RNG.seed(seed)
    _RANDOM["seed"] = seed
    _RANDOM["used"] = False


class _Builtin:
    """An allowlisted function, as a value a script can call or pass around."""

    __slots__ = ("name", "fn", "keywords")

    def __init__(self, name: str, fn: Callable[..., Any], keywords: frozenset[str] = frozenset()):
        self.name = name
        self.fn = fn
        self.keywords = keywords

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.fn(*args, **kwargs)

    def __repr__(self) -> str:
        return f"<builtin {self.name}>"

    def __deepcopy__(self, memo: dict[int, Any]) -> "_Builtin":
        return self


class _Function:
    """A function the script defined with `def` or `lambda`."""

    __slots__ = ("name", "params", "defaults", "body", "closure", "evaluator", "is_lambda")

    def __init__(self, name, params, defaults, body, closure, evaluator, is_lambda):
        self.name = name
        self.params = params
        self.defaults = defaults
        self.body = body
        self.closure = closure
        self.evaluator = evaluator
        self.is_lambda = is_lambda

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.evaluator.call_function(self, args, kwargs)

    def __repr__(self) -> str:
        return f"<function {self.name}>"

    def __deepcopy__(self, memo: dict[int, Any]) -> "_Function":
        return self


_CALLABLES = (_Builtin, _Function)


def _number(value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _err("TypeError", "Arithmetic only works on numbers")
    return value


def _int(value: Any, what: str = "Expected an integer") -> int:
    if not _is_int(value):
        raise _err("TypeError", what)
    return value


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_size(value: Any) -> Any:
    if isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > LIMITS.max_int_bits:
        raise ScriptError("Number too large")
    if isinstance(value, complex):
        raise _err("ValueError", "Result is not a real number")
    if isinstance(value, (list, dict)) and len(value) > LIMITS.max_sequence:
        raise ScriptError("List too long")
    if isinstance(value, str) and len(value) > LIMITS.max_str:
        raise ScriptError("String too long")
    return value


def _weight(value: Any) -> int:
    """How many nodes a value holds when fully expanded: one per item at every depth, plus
    one per 8 string characters.

    Lists and dicts can share parts (`x = [x, x]` doubles the expanded size), so every value a
    script builds is weighed. It is charged to the op budget, and a value over
    `LIMITS.max_weight` nodes is refused, which keeps comparisons, `str()` and the output small.
    A list that contains itself counts until it hits the limit.
    """
    total = 0
    stack = [value]
    limit = LIMITS.max_weight
    while stack:
        item = stack.pop()
        total += 1
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, str):
            total += len(item) // 8
        if total > limit:
            raise ScriptError("Value too large")
    return total


def _seq(value: Any) -> list[Any]:
    if not isinstance(value, (list, tuple)):
        raise _err("TypeError", "Expected a list")
    return list(value)


def _iter(value: Any) -> list[Any]:
    """A list's items, a string's characters or a dict's keys, as a new list."""
    if isinstance(value, (list, tuple, str, dict)):
        return list(value)
    raise _err("TypeError", "Expected a list, string or dict")


def _key(value: Any) -> Any:
    if not isinstance(value, _SCALARS):
        raise _err("TypeError", "Dict keys must be strings or numbers")
    return value


def _norm(value: Any) -> Any:
    """Checks that a builtin returned a plain value; tuples become lists."""
    if isinstance(value, tuple):
        return [_norm(v) for v in value]
    if not isinstance(value, (*_SCALARS, list, dict, *_CALLABLES)):
        raise ScriptError("That function returned something not allowed")
    return value


def _materialize(items: Any) -> list[Any]:
    """A lazy iterator as a list (tuples become lists), stopping early if it grows past the list limit."""
    out = list(itertools.islice(items, LIMITS.max_sequence + 1))
    if len(out) > LIMITS.max_sequence:
        raise ScriptError("List too long")
    return [list(x) if isinstance(x, tuple) else x for x in out]


def _str_arg(value: Any) -> str:
    if not isinstance(value, str):
        raise _err("TypeError", "Expected a string")
    return value


# random


def _drawn(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Marks the run as having used randomness, so its seed is reported."""
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        _RANDOM["used"] = True
        return fn(*args, **kwargs)
    return wrapped


def _seed(n: Any) -> None:
    n = _int(n, "random.seed() takes an integer")
    if n.bit_length() > 256:
        raise _err("ValueError", "Seed too large")
    _RNG.seed(n)
    _RANDOM["seed"] = n
    _RANDOM["used"] = True


def _sample(population: Any, k: Any) -> list[Any]:
    if not _is_int(k) or k > LIMITS.max_sequence:
        raise _err("ValueError", "k must be an integer up to the list limit")
    return _RNG.sample(_seq(population), k)


def _choices(population: Any, weights: Any = None, k: Any = 1) -> list[Any]:
    if not _is_int(k) or not 0 <= k <= LIMITS.max_sequence:
        raise _err("ValueError", "k must be an integer up to the list limit")
    if weights is not None:
        weights = [_number(w) for w in _seq(weights)]
    return _RNG.choices(_seq(population), weights, k=k)


def _choice(xs: Any) -> Any:
    items = _seq(xs)
    if not items:
        raise _err("IndexError", "Cannot choose from an empty list")
    return _RNG.choice(items)


def _shuffled(xs: Any) -> list[Any]:
    out = _seq(xs)
    _RNG.shuffle(out)
    return out


# builtins


def _safe_range(*args: Any) -> list[int]:
    if not 1 <= len(args) <= 3 or not all(_is_int(a) for a in args):
        raise _err("TypeError", "range() takes 1-3 integers")
    r = range(*args)
    if len(r) > LIMITS.max_sequence:
        raise ScriptError("range too long")
    return list(r)


_MISSING = object()


def _sorted(xs: Any, key: Any = None, reverse: Any = False) -> list[Any]:
    return sorted(_iter(xs), key=key, reverse=bool(reverse))


def _minmax(pick: Callable[..., Any]) -> Callable[..., Any]:
    def fn(*a: Any, key: Any = None, default: Any = _MISSING) -> Any:
        if not a:
            raise _err("TypeError", "Expected at least one argument")
        items = _iter(a[0]) if len(a) == 1 else list(a)
        extra = {} if default is _MISSING else {"default": default}
        return pick(items, key=key, **extra)
    return fn


def _callable(fn: Any, what: str) -> Any:
    if not isinstance(fn, _CALLABLES):
        raise _err("TypeError", what)
    return fn


def _map(fn: Any, *xs: Any) -> list[Any]:
    if not xs:
        raise _err("TypeError", "map() takes a function and at least one list")
    _callable(fn, "map() takes a function and at least one list")
    return _materialize(map(fn, *(_iter(x) for x in xs)))


def _filter(fn: Any, xs: Any) -> list[Any]:
    if fn is None:
        return [x for x in _iter(xs) if x]
    _callable(fn, "filter() takes a function and a list")
    return _materialize(filter(fn, _iter(xs)))


def _enumerate(xs: Any, start: Any = 0) -> list[Any]:
    return [[i, x] for i, x in enumerate(_iter(xs), _int(start))]


def _zip(*xs: Any) -> list[Any]:
    return [list(t) for t in zip(*(_iter(x) for x in xs))]


def _set(xs: Any = ()) -> list[Any]:
    """Unique items, in first-seen order, as a list (there is no set type)."""
    return list(dict.fromkeys(_key(x) for x in _iter(xs)))


def _dict(xs: Any = None) -> dict[Any, Any]:
    if xs is None:
        return {}
    if isinstance(xs, dict):
        return dict(xs)
    out: dict[Any, Any] = {}
    for pair in _seq(xs):
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise _err("TypeError", "dict() takes a list of [key, value] pairs")
        out[_key(pair[0])] = pair[1]
    return out


def _sum(xs: Any, start: Any = 0) -> Any:
    return sum(_seq(xs), _number(start))


def _len(x: Any) -> int:
    if not isinstance(x, (list, tuple, str, dict)):
        raise _err("TypeError", "len() takes a list, string or dict")
    return len(x)


def _to_int(x: Any, base: Any = _MISSING) -> int:
    if isinstance(x, str):
        if len(x) > 1000:
            raise ScriptError("String too long to convert")
        return int(x) if base is _MISSING else int(x, _int(base))
    if base is not _MISSING:
        raise _err("TypeError", "int() takes a base only with a string")
    if isinstance(x, bool):
        return int(x)
    return int(_number(x))


def _to_float(x: Any) -> float:
    if isinstance(x, str):
        if len(x) > 1000:
            raise ScriptError("String too long to convert")
        return float(x)
    if isinstance(x, bool):
        return float(x)
    return float(_number(x))


def _to_str(x: Any = "") -> str:
    _weight(x)
    return _check_size(str(x))


def _round(x: Any, n: Any = None) -> Any:
    if n is None:
        return round(_number(x))
    return round(_number(x), _int(n))


def _pow(a: Any, b: Any) -> Any:
    a, b = _number(a), _number(b)
    if _is_int(a) and _is_int(b) and b > 0 and abs(a) > 1 and b * math.log2(abs(a)) > LIMITS.max_int_bits:
        raise ScriptError("Number too large")
    return _check_size(a ** b if not (_is_int(a) and _is_int(b) and b < 0) else float(a) ** b)


def _chr(n: Any) -> str:
    return chr(_int(n))


def _ord(s: Any) -> int:
    s = _str_arg(s)
    if len(s) != 1:
        raise _err("TypeError", "ord() takes a single character")
    return ord(s)


def _isinstance(value: Any, kind: Any) -> bool:
    kinds = kind if isinstance(kind, list) else [kind]
    types: list[type] = []
    for k in kinds:
        if not isinstance(k, _Builtin) or k.name not in _TYPE_NAMES:
            raise _err("TypeError", "isinstance() takes int, float, str, list, dict or bool")
        types.append(_TYPE_NAMES[k.name])
    if isinstance(value, bool) and bool not in types:
        return False
    return isinstance(value, tuple(types))


def _first(xs: Any, default: Any = _MISSING) -> Any:
    items = _iter(xs)
    if items:
        return items[0]
    if default is _MISSING:
        raise _err("StopIteration", "next() on an empty list")
    return default


def _bool(x: Any = False) -> bool:
    return bool(x)


def _repr(x: Any) -> str:
    _weight(x)
    return _check_size(repr(x))


def _type(x: Any) -> Any:
    """The builtin for the value's type (so `type(x) == list` works), or 'NoneType'/'function'."""
    if x is None:
        return "NoneType"
    if isinstance(x, _CALLABLES):
        return "function"
    for name, kind in (("bool", bool), ("int", int), ("float", float), ("str", str), ("list", (list, tuple)), ("dict", dict)):
        if isinstance(x, kind):
            return _BUILTINS[name]
    raise _err("TypeError", "Unknown value type")


def _cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _table(rows: Any, headers: Any = None) -> str:
    """A Markdown pipe table from a list of lists or a list of dicts.

    With lists and no `headers`, the first row is the header. With dicts, the headers are
    the keys in first-seen order unless given. Columns of numbers are right-aligned.
    """
    rows = _seq(rows)
    if rows and all(isinstance(r, dict) for r in rows):
        if headers is None:
            headers = list(dict.fromkeys(k for r in rows for k in r))
        headers = _seq(headers)
        body = [[r.get(_key(h)) for h in headers] for r in rows]
    else:
        if any(not isinstance(r, (list, tuple)) for r in rows):
            raise _err("TypeError", "table() takes a list of lists or a list of dicts")
        body = [list(r) for r in rows]
        if headers is None:
            if not body:
                raise _err("ValueError", "table() needs headers or at least one row")
            headers, body = body[0], body[1:]
        headers = _seq(headers)
    width = len(headers)
    if width == 0:
        raise _err("ValueError", "table() needs at least one column")
    for r in body:
        if len(r) > width:
            raise _err("ValueError", f"A row has {len(r)} cells but there are {width} headers")
        r.extend([None] * (width - len(r)))
    numeric = [
        any(r[i] is not None for r in body)
        and all(r[i] is None or (isinstance(r[i], (int, float)) and not isinstance(r[i], bool)) for r in body)
        for i in range(width)
    ]
    lines = [
        "| " + " | ".join(_cell(h) for h in headers) + " |",
        "| " + " | ".join("---:" if n else "---" for n in numeric) + " |",
    ]
    size = sum(map(len, lines))
    for r in body:
        line = "| " + " | ".join(_cell(v) for v in r) + " |"
        size += len(line) + 1
        if size > LIMITS.max_str:
            raise ScriptError("String too long")
        lines.append(line)
    return _check_size("\n".join(lines))


_FUNCS: dict[str, Callable[..., Any]] = {
    "abs": lambda x: abs(_number(x)),
    "round": _round,
    "min": _minmax(min),
    "max": _minmax(max),
    "sum": _sum,
    "len": _len,
    "int": _to_int,
    "float": _to_float,
    "str": _to_str,
    "bool": _bool,
    "sorted": _sorted,
    "list": lambda xs=(): _iter(xs),
    "tuple": lambda xs=(): _iter(xs),
    "range": _safe_range,
    "zip": _zip,
    "enumerate": _enumerate,
    "any": lambda xs: any(_iter(xs)),
    "all": lambda xs: all(_iter(xs)),
    "set": _set,
    "dict": _dict,
    "reversed": lambda xs: _iter(xs)[::-1],
    "filter": _filter,
    "map": _map,
    "divmod": lambda a, b: list(divmod(_number(a), _number(b))),
    "pow": _pow,
    "chr": _chr,
    "ord": _ord,
    "isinstance": _isinstance,
    "next": _first,
    "repr": _repr,
    "type": _type,
    "table": _table,
}
_FUNC_KEYWORDS: dict[str, frozenset[str]] = {
    "table": frozenset({"headers"}),
    "sorted": frozenset({"key", "reverse"}),
    "min": frozenset({"key", "default"}),
    "max": frozenset({"key", "default"}),
}


# Modules


def _stat_list(xs: Any) -> list[Any]:
    return [_number(x) for x in _seq(xs)]


def _quantiles(xs: Any, n: Any = 4) -> list[float]:
    if not _is_int(n) or not 1 <= n <= 1000:
        raise _err("ValueError", "n must be an integer from 1 to 1000")
    return statistics.quantiles(_stat_list(xs), n=n)


def _mode(xs: Any) -> Any:
    return statistics.mode([_key(x) for x in _seq(xs)])


def _timestamp(value: Any) -> float:
    """Unix seconds from a number or an ISO 8601 string (UTC if it has no offset)."""
    if isinstance(value, str):
        return _parse_time(value)
    return float(_number(value))


def _parse_time(text: Any) -> float:
    text = _str_arg(text).strip()
    if len(text) > 64:
        raise _err("ValueError", "Time string too long")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00") if text.endswith("Z") else text)
    except ValueError:
        raise _err("ValueError", f"Not an ISO 8601 time: {text!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _iso(ts: Any = None) -> str:
    seconds = _time.time() if ts is None else _timestamp(ts)
    try:
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        raise _err("ValueError", "Time out of range") from None


def _duration(seconds: Any, parts: Any = 2) -> str:
    """'3h 12m', '2d 4h', '45s': the largest `parts` units, rounded down."""
    total = _number(seconds)
    if not math.isfinite(total):
        raise _err("ValueError", "Duration must be finite")
    parts = _int(parts)
    if parts < 1:
        raise _err("ValueError", "parts must be at least 1")
    sign = "-" if total < 0 else ""
    remaining = int(abs(total))
    amounts = []
    for name, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        amount, remaining = divmod(remaining, size)
        amounts.append((amount, name))
    start = next((i for i, (amount, _) in enumerate(amounts) if amount), None)
    if start is None:
        return "0s"
    return sign + " ".join(f"{a}{n}" for a, n in amounts[start:start + parts] if a)


def _utc(ts: Any) -> datetime:
    seconds = _time.time() if ts is None else _timestamp(ts)
    try:
        return datetime.fromtimestamp(seconds, timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise _err("ValueError", "Time out of range") from None


def _weekday(ts: Any = None) -> str:
    return _utc(ts).strftime("%A")


def _day_start(ts: Any = None) -> float:
    return _utc(ts).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


# collections, re, json, bisect, functools, copy


def _counter(xs: Any = None) -> dict[Any, Any]:
    """Counts as a plain dict, most common first (ties keep first-seen order)."""
    out: dict[Any, Any] = {}
    if xs is None:
        return out
    if isinstance(xs, dict):
        for k, v in xs.items():
            out[_key(k)] = _number(v)
    else:
        for x in _iter(xs):
            k = _key(x)
            out[k] = out.get(k, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: kv[1], reverse=True))


def _most_common(d: dict[Any, Any], n: Any = None) -> list[Any]:
    items = sorted(([k, v] for k, v in d.items()), key=lambda kv: kv[1], reverse=True)
    return items if n is None else items[:max(0, _int(n))]


MAX_PATTERN_CHARS = 1000
_RE_FLAGS = {
    "IGNORECASE": re.IGNORECASE, "I": re.IGNORECASE,
    "MULTILINE": re.MULTILINE, "M": re.MULTILINE,
    "DOTALL": re.DOTALL, "S": re.DOTALL,
}
_RE_FLAG_MASK = re.IGNORECASE | re.MULTILINE | re.DOTALL


def _pattern(pattern: Any, flags: Any) -> re.Pattern[str]:
    """A compiled regex. A slow pattern is only stopped by the worker's time limit: the op
    budget can't see inside `re`."""
    pattern = _str_arg(pattern)
    if len(pattern) > MAX_PATTERN_CHARS:
        raise ScriptError(f"Pattern too long (over {MAX_PATTERN_CHARS} characters)")
    flags = _int(flags, "flags must be re.IGNORECASE, re.MULTILINE and/or re.DOTALL")
    if flags & ~_RE_FLAG_MASK:
        raise _err("ValueError", "flags must be re.IGNORECASE, re.MULTILINE and/or re.DOTALL")
    try:
        return re.compile(pattern, flags)
    except re.error as e:
        raise _err("ValueError", f"Bad regex: {e}") from None


class _Match(dict):
    """A regex match: a dict of its groups by number and name (`m[0]`, `m[1]`, `m['year']`),
    with Python's match methods (`m.group(1)`, `m.groups()`, `m.start()`, `m.span()`)."""

    __slots__ = ("spans", "count", "names")

    def __deepcopy__(self, memo: dict[int, Any]) -> "_Match":
        return self.__copy__()

    def __copy__(self) -> "_Match":
        out = _Match(self)
        out.spans, out.count, out.names = self.spans, self.count, self.names
        return out


def _match_value(m: "re.Match[str] | None") -> "_Match | None":
    if m is None:
        return None
    out = _Match()
    out[0] = m.group(0)
    groups = m.groups()
    for i, g in enumerate(groups, 1):
        out[i] = g
    named = m.groupdict()
    out.update(named)
    out.spans = {i: list(m.span(i)) for i in range(len(groups) + 1)}
    for name in named:
        out.spans[name] = list(m.span(name))
    out.count = len(groups)
    out.names = list(named)
    return out


def _group_key(m: _Match, i: Any) -> Any:
    if not (_is_int(i) or isinstance(i, str)) or i not in m.spans:
        raise _err("IndexError", "no such group")
    return i


def _match_group(m: _Match, *idx: Any) -> Any:
    if not idx:
        return m[0]
    if len(idx) == 1:
        return m[_group_key(m, idx[0])]
    return [m[_group_key(m, i)] for i in idx]


def _re_search(how: str) -> Callable[..., Any]:
    def fn(pattern: Any, text: Any, flags: Any = 0) -> Any:
        compiled = _pattern(pattern, flags)
        return _match_value(getattr(compiled, how)(_str_arg(text)))
    return fn


def _re_findall(pattern: Any, text: Any, flags: Any = 0) -> list[Any]:
    return _materialize(iter(_pattern(pattern, flags).findall(_str_arg(text))))


def _re_finditer(pattern: Any, text: Any, flags: Any = 0) -> list[Any]:
    return _materialize(_match_value(m) for m in _pattern(pattern, flags).finditer(_str_arg(text)))


def _re_split(pattern: Any, text: Any, maxsplit: Any = 0, flags: Any = 0) -> list[Any]:
    return _pattern(pattern, flags).split(_str_arg(text), _int(maxsplit))


def _re_sub(pattern: Any, repl: Any, text: Any, count: Any = 0, flags: Any = 0) -> str:
    r"""`re.sub`, built piece by piece so it can't grow past the string limit. `repl` is a
    template string (`\1`, `\g<name>`) or a function taking the match."""
    compiled = _pattern(pattern, flags)
    text = _str_arg(text)
    count = _int(count)
    if not isinstance(repl, str):
        _callable(repl, "re.sub() takes a string or a function as the replacement")
    pieces: list[str] = []
    size = 0
    last = 0
    for n, m in enumerate(compiled.finditer(text)):
        if count and n >= count:
            break
        if isinstance(repl, str):
            try:
                piece = m.expand(repl)
            except (re.error, IndexError) as e:
                raise _err("ValueError", f"Bad replacement: {e}") from None
        else:
            piece = repl(_match_value(m))
            if not isinstance(piece, str):
                raise _err("TypeError", "The re.sub() replacement function must return a string")
        pieces.append(text[last:m.start()])
        pieces.append(piece)
        size += m.start() - last + len(piece)
        if size > LIMITS.max_str:
            raise ScriptError("String too long")
        last = m.end()
    pieces.append(text[last:])
    return _check_size("".join(pieces))


MAX_JSON_DEPTH = 100


def _json_dumps(value: Any, indent: Any = None, sort_keys: Any = False) -> str:
    _weight(value)
    if indent is not None and not (_is_int(indent) and 0 <= indent <= 8):
        raise _err("ValueError", "indent must be an integer from 0 to 8")
    try:
        return _check_size(json.dumps(value, indent=indent, sort_keys=bool(sort_keys), ensure_ascii=False))
    except TypeError:
        raise _err("TypeError", "json.dumps() takes numbers, strings, lists, dicts, True/False and None") from None
    except (RecursionError, ValueError):
        raise _err("ValueError", "That value can't be written as JSON (nested too deeply, or contains itself)") from None


def _json_loads(text: Any) -> Any:
    text = _str_arg(text)
    try:
        value = json.loads(text)
    except RecursionError:
        raise _err("ValueError", "JSON nested too deeply") from None
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            raise _err("ValueError", f"JSON nested deeper than {MAX_JSON_DEPTH} levels")
        if isinstance(item, list):
            stack.extend((x, depth + 1) for x in item)
        elif isinstance(item, dict):
            stack.extend((x, depth + 1) for x in item.values())
    return value


def _sorted_list(xs: Any) -> list[Any]:
    if not isinstance(xs, list):
        raise _err("TypeError", "Expected a list")
    return xs


def _bisect(fn: Callable[..., int]) -> Callable[..., int]:
    def wrapped(xs: Any, x: Any, key: Any = None) -> int:
        if key is not None:
            _callable(key, "key must be a function")
        return fn(_sorted_list(xs), x, key=key)
    return wrapped


def _insort(xs: Any, x: Any, key: Any = None) -> None:
    if key is not None:
        _callable(key, "key must be a function")
    bisect.insort(_sorted_list(xs), x, key=key)
    _grown(xs)


def _reduce(fn: Any, xs: Any, initial: Any = _MISSING) -> Any:
    _callable(fn, "reduce() takes a function and a list")
    items = _iter(xs)
    if initial is _MISSING:
        if not items:
            raise _err("TypeError", "reduce() of empty list with no initial value")
        return functools.reduce(fn, items)
    return functools.reduce(fn, items, initial)


def _deepcopy(value: Any) -> Any:
    _weight(value)
    return copy.deepcopy(value)


def _shallow_copy(value: Any) -> Any:
    if isinstance(value, _Match):
        return value.__copy__()
    if isinstance(value, list):
        return list(value)
    if isinstance(value, dict):
        return dict(value)
    return value


def _accumulate(xs: Any, fn: Any = None, initial: Any = None) -> list[Any]:
    if fn is not None:
        _callable(fn, "accumulate() takes a list and an optional function")
    return _materialize(itertools.accumulate(_iter(xs), fn, initial=initial))


def _combinations(xs: Any, r: Any) -> list[Any]:
    return _materialize(itertools.combinations(_iter(xs), _int(r)))


def _permutations(xs: Any, r: Any = None) -> list[Any]:
    return _materialize(itertools.permutations(_iter(xs), None if r is None else _int(r)))


def _product(*xs: Any, repeat: Any = 1) -> list[Any]:
    return _materialize(itertools.product(*(_iter(x) for x in xs), repeat=_int(repeat)))


def _chain(*xs: Any) -> list[Any]:
    return _materialize(itertools.chain(*(_iter(x) for x in xs)))


def _pairwise(xs: Any) -> list[Any]:
    return _materialize(itertools.pairwise(_iter(xs)))


# Game data, set by the bot (`set_game_data`) or sent to the worker when it starts.
_GAME: dict[str, Any] = {"exp": None, "cumulative": None, "item_values": None}
MAX_LEVEL = 999


def set_game_data(exp_for_level: list[int] | None, item_values: dict[str, int] | None) -> None:
    """Loads the tables behind `game.*`.

    Args:
        exp_for_level: Index `n` holds the exp needed to go from level n-1 to n (from
            `ravenpy.experience_for_level`), for n from 0 to `MAX_LEVEL`.
        item_values: Item name to credit value (`data/item_values.json`).
    """
    if exp_for_level is not None:
        exp = [int(x) for x in exp_for_level]
        _GAME["exp"] = exp
        _GAME["cumulative"] = list(itertools.accumulate(exp))
    if item_values is not None:
        _GAME["item_values"] = {str(k).lower(): v for k, v in item_values.items()}


def _game_table(name: str) -> Any:
    table = _GAME[name]
    if table is None:
        raise _err("RuntimeError", "Game data is not loaded")
    return table


def _level(n: Any) -> int:
    n = _int(n, "Levels are integers")
    if not 1 <= n <= MAX_LEVEL:
        raise _err("ValueError", f"Levels go from 1 to {MAX_LEVEL}")
    return n


def _exp_for_level(n: Any) -> int:
    return _game_table("exp")[_level(n)]


def _exp_between(a: Any, b: Any) -> int:
    a, b = _level(a), _level(b)
    cumulative = _game_table("cumulative")
    if b < a:
        return -(cumulative[a] - cumulative[b])
    return cumulative[b] - cumulative[a]


def _exp_to_next(level: Any) -> int:
    level = _level(level)
    if level >= MAX_LEVEL:
        raise _err("ValueError", f"Level {MAX_LEVEL} is the highest")
    return _game_table("exp")[level + 1]


def _level_for_exp(exp: Any, start: Any = 1) -> int:
    """The highest level reached with `exp` exp, starting at the beginning of level `start`
    (so `exp_between(start, result) <= exp`), capped at `MAX_LEVEL`."""
    exp = _number(exp)
    if exp < 0:
        raise _err("ValueError", "exp can't be negative")
    start = _level(start)
    cumulative = _game_table("cumulative")
    reached = bisect.bisect_right(cumulative, cumulative[start] + exp, lo=start) - 1
    return min(reached, MAX_LEVEL)


def _item_value(name: Any) -> Any:
    return _game_table("item_values").get(_str_arg(name).strip().lower())


_MODULES: dict[str, dict[str, _Builtin]] = {
    "math": {name: _Builtin(f"math.{name}", getattr(math, name)) for name in _MATH_NAMES},
    "random": {
        name: _Builtin(f"random.{name}", fn, kws) for name, fn, kws in (
            ("random", _drawn(lambda: _RNG.random()), frozenset()),
            ("uniform", _drawn(lambda a, b: _RNG.uniform(_number(a), _number(b))), frozenset()),
            ("randint", _drawn(lambda a, b: _RNG.randint(_int(a), _int(b))), frozenset()),
            ("randrange", _drawn(lambda *a: _RNG.randrange(*(_int(x) for x in a))), frozenset()),
            ("choice", _drawn(_choice), frozenset()),
            ("choices", _drawn(_choices), frozenset({"weights", "k"})),
            ("sample", _drawn(_sample), frozenset({"k"})),
            ("shuffle", _drawn(_shuffled), frozenset()),
            ("seed", _seed, frozenset()),
        )
    },
    "statistics": {
        name: _Builtin(f"statistics.{name}", fn, kws) for name, fn, kws in (
            ("mean", lambda xs: statistics.mean(_stat_list(xs)), frozenset()),
            ("fmean", lambda xs: statistics.fmean(_stat_list(xs)), frozenset()),
            ("median", lambda xs: statistics.median(_stat_list(xs)), frozenset()),
            ("mode", _mode, frozenset()),
            ("stdev", lambda xs: statistics.stdev(_stat_list(xs)), frozenset()),
            ("pstdev", lambda xs: statistics.pstdev(_stat_list(xs)), frozenset()),
            ("variance", lambda xs: statistics.variance(_stat_list(xs)), frozenset()),
            ("pvariance", lambda xs: statistics.pvariance(_stat_list(xs)), frozenset()),
            ("quantiles", _quantiles, frozenset({"n"})),
        )
    },
    "time": {
        name: _Builtin(f"time.{name}", fn, kws) for name, fn, kws in (
            ("now", lambda: _time.time(), frozenset()),
            ("time", lambda: _time.time(), frozenset()),
            ("parse", _parse_time, frozenset()),
            ("iso", _iso, frozenset()),
            ("since", lambda t: _time.time() - _timestamp(t), frozenset()),
            ("until", lambda t: _timestamp(t) - _time.time(), frozenset()),
            ("duration", _duration, frozenset({"parts"})),
            ("weekday", _weekday, frozenset()),
            ("day_start", _day_start, frozenset()),
        )
    },
    "itertools": {
        name: _Builtin(f"itertools.{name}", fn, kws) for name, fn, kws in (
            ("accumulate", _accumulate, frozenset({"initial"})),
            ("combinations", _combinations, frozenset()),
            ("permutations", _permutations, frozenset()),
            ("product", _product, frozenset({"repeat"})),
            ("chain", _chain, frozenset()),
            ("pairwise", _pairwise, frozenset()),
        )
    },
    "game": {
        name: _Builtin(f"game.{name}", fn, kws) for name, fn, kws in (
            ("exp_for_level", _exp_for_level, frozenset()),
            ("exp_between", _exp_between, frozenset()),
            ("exp_to_next", _exp_to_next, frozenset()),
            ("level_for_exp", _level_for_exp, frozenset({"start"})),
            ("item_value", _item_value, frozenset()),
        )
    },
    "collections": {
        name: _Builtin(f"collections.{name}", _counter) for name in ("Counter", "counter")
    },
    "re": {
        name: _Builtin(f"re.{name}", fn, kws) for name, fn, kws in (
            ("search", _re_search("search"), frozenset({"flags"})),
            ("match", _re_search("match"), frozenset({"flags"})),
            ("fullmatch", _re_search("fullmatch"), frozenset({"flags"})),
            ("findall", _re_findall, frozenset({"flags"})),
            ("finditer", _re_finditer, frozenset({"flags"})),
            ("split", _re_split, frozenset({"maxsplit", "flags"})),
            ("sub", _re_sub, frozenset({"count", "flags"})),
            ("escape", lambda s: re.escape(_str_arg(s)), frozenset()),
        )
    },
    "json": {
        name: _Builtin(f"json.{name}", fn, kws) for name, fn, kws in (
            ("dumps", _json_dumps, frozenset({"indent", "sort_keys"})),
            ("loads", _json_loads, frozenset()),
        )
    },
    "bisect": {
        name: _Builtin(f"bisect.{name}", fn, frozenset({"key"})) for name, fn in (
            ("bisect_left", _bisect(bisect.bisect_left)),
            ("bisect_right", _bisect(bisect.bisect_right)),
            ("bisect", _bisect(bisect.bisect_right)),
            ("insort", _insort),
        )
    },
    "functools": {"reduce": _Builtin("functools.reduce", _reduce)},
    "copy": {
        "deepcopy": _Builtin("copy.deepcopy", _deepcopy),
        "copy": _Builtin("copy.copy", _shallow_copy),
    },
}
_MODULE_CONSTANTS: dict[str, dict[str, Any]] = {
    "math": {"pi": math.pi, "e": math.e, "tau": math.tau, "inf": math.inf},
    "game": {"max_level": MAX_LEVEL},
    "re": dict(_RE_FLAGS),
}
_BUILTINS: dict[str, _Builtin] = {
    **{name: _Builtin(name, fn, _FUNC_KEYWORDS.get(name, frozenset())) for name, fn in _FUNCS.items()},
    # Bare math names (`floor(x)`), as before; a builtin of the same name wins.
    **{name: b for name, b in _MODULES["math"].items() if name not in _FUNCS},
}


# Methods


def _join(sep: str, xs: Any) -> str:
    parts = _iter(xs)
    if not all(isinstance(p, str) for p in parts):
        raise _err("TypeError", "join() needs a list of strings")
    if sum(map(len, parts)) + len(sep) * len(parts) > LIMITS.max_str:
        raise ScriptError("String too long")
    return sep.join(parts)


def _replace(s: str, old: str, new: str, count: int = -1) -> str:
    _str_arg(old), _str_arg(new)
    if not old:
        worst = len(s) + (len(s) + 1) * len(new)
    else:
        worst = len(s) + s.count(old) * max(0, len(new) - len(old))
    if worst > LIMITS.max_str:
        raise ScriptError("String too long")
    return s.replace(old, new, _int(count))


def _split(s: str, sep: Any = None, maxsplit: Any = -1) -> list[str]:
    if sep is not None:
        _str_arg(sep)
    return s.split(sep, _int(maxsplit))


def _rsplit(s: str, sep: Any = None, maxsplit: Any = -1) -> list[str]:
    if sep is not None:
        _str_arg(sep)
    return s.rsplit(sep, _int(maxsplit))


def _pad(method: Callable[..., str]) -> Callable[..., str]:
    def fn(s: str, width: Any, fill: Any = " ") -> str:
        width = _int(width)
        if width > MAX_STR_WIDTH:
            raise ScriptError(f"Width over {MAX_STR_WIDTH} is not allowed")
        return method(s, width, _str_arg(fill))
    return fn


def _zfill(s: str, width: Any) -> str:
    width = _int(width)
    if width > MAX_STR_WIDTH:
        raise ScriptError(f"Width over {MAX_STR_WIDTH} is not allowed")
    return s.zfill(width)


def _list_index(xs: list[Any], x: Any) -> int:
    try:
        return xs.index(x)
    except ValueError:
        raise _err("ValueError", "Item not in list") from None


def _grown(xs: Any) -> None:
    if len(xs) > LIMITS.max_sequence:
        raise ScriptError("List too long")


def _append(xs: list[Any], x: Any) -> None:
    xs.append(x)
    _grown(xs)


def _extend(xs: list[Any], items: Any) -> None:
    items = _iter(items)
    if len(xs) + len(items) > LIMITS.max_sequence:
        raise ScriptError("List too long")
    xs.extend(items)


def _insert(xs: list[Any], i: Any, x: Any) -> None:
    xs.insert(_int(i), x)
    _grown(xs)


def _list_pop(xs: list[Any], i: Any = -1) -> Any:
    if not xs:
        raise _err("IndexError", "pop from empty list")
    try:
        return xs.pop(_int(i))
    except IndexError:
        raise _err("IndexError", "pop index out of range") from None


def _remove(xs: list[Any], x: Any) -> None:
    try:
        xs.remove(x)
    except ValueError:
        raise _err("ValueError", "Item not in list") from None


def _sort(xs: list[Any], key: Any = None, reverse: Any = False) -> None:
    xs.sort(key=key, reverse=bool(reverse))


def _dict_pop(d: dict[Any, Any], k: Any, default: Any = _MISSING) -> Any:
    if default is _MISSING:
        if _key(k) not in d:
            raise _err("KeyError", repr(k))
        return d.pop(k)
    return d.pop(_key(k), default)


def _setdefault(d: dict[Any, Any], k: Any, default: Any = None) -> Any:
    value = d.setdefault(_key(k), default)
    _grown(d)
    return value


def _update(d: dict[Any, Any], other: Any) -> None:
    d.update(_dict(other))
    _grown(d)


def _str_format(s: str, *args: Any, **kwargs: Any) -> str:
    """`str.format` with plain fields only: `{}`, `{0}`, `{name}`, each with an optional
    `!s` and a simple spec, as in f-strings. No `{0.attr}` or `{0[key]}`."""
    out: list[str] = []
    size = 0
    auto = 0
    numbering: str | None = None
    for literal, field, spec, conversion in string.Formatter().parse(s):
        out.append(literal)
        size += len(literal)
        if field is None:
            continue
        if field == "" or field.isdecimal():
            mode = "auto" if field == "" else "manual"
            if numbering not in (None, mode):
                raise _err("ValueError", "cannot switch between automatic and manual field numbering")
            numbering = mode
            index = auto if field == "" else int(field)
            auto += field == ""
            if index >= len(args):
                raise _err("IndexError", f"Replacement index {index} out of range")
            value = args[index]
        elif field.isidentifier() and not field.startswith("_"):
            if field not in kwargs:
                raise _err("KeyError", repr(field))
            value = kwargs[field]
        else:
            raise ScriptError("str.format fields can only be {}, {0} or {name} (no . or [])")
        if conversion not in (None, "s"):
            raise ScriptError("Only the !s conversion is allowed in str.format")
        if spec and ("{" in spec or "}" in spec):
            raise ScriptError("Format specs can't contain fields")
        _weight(value)
        text = _format_field(value, spec or "")
        size += len(text)
        if size > LIMITS.max_str:
            raise ScriptError("String too long")
        out.append(text)
    return _check_size("".join(out))


# Methods by exact receiver type. Each is an explicit function (no getattr). The list and
# dict ones that change their receiver only ever touch the script's own values: results
# are copied before a script sees them. dict views come back as lists.
_METHODS: dict[type, dict[str, Callable[..., Any]]] = {
    str: {
        "lower": lambda s: s.lower(),
        "upper": lambda s: s.upper(),
        "title": lambda s: s.title(),
        "capitalize": lambda s: s.capitalize(),
        "strip": lambda s, chars=None: s.strip(None if chars is None else _str_arg(chars)),
        "lstrip": lambda s, chars=None: s.lstrip(None if chars is None else _str_arg(chars)),
        "rstrip": lambda s, chars=None: s.rstrip(None if chars is None else _str_arg(chars)),
        "split": _split,
        "rsplit": _rsplit,
        "splitlines": lambda s: s.splitlines(),
        "join": _join,
        "replace": _replace,
        "startswith": lambda s, p: s.startswith(_str_arg(p)),
        "endswith": lambda s, p: s.endswith(_str_arg(p)),
        "count": lambda s, sub: s.count(_str_arg(sub)),
        "find": lambda s, sub: s.find(_str_arg(sub)),
        "isdigit": lambda s: s.isdigit(),
        "isalpha": lambda s: s.isalpha(),
        "isalnum": lambda s: s.isalnum(),
        "ljust": _pad(str.ljust),
        "rjust": _pad(str.rjust),
        "center": _pad(str.center),
        "zfill": _zfill,
        "format": _str_format,
    },
    list: {
        "index": _list_index,
        "count": lambda xs, x: xs.count(x),
        "append": _append,
        "extend": _extend,
        "insert": _insert,
        "pop": _list_pop,
        "remove": _remove,
        "sort": _sort,
        "reverse": lambda xs: xs.reverse(),
        "copy": lambda xs: list(xs),
    },
    dict: {
        "get": lambda d, k, default=None: d.get(_key(k), default),
        "keys": lambda d: list(d.keys()),
        "values": lambda d: list(d.values()),
        "items": lambda d: [[k, v] for k, v in d.items()],
        "pop": _dict_pop,
        "setdefault": _setdefault,
        "update": _update,
        "copy": lambda d: dict(d),
        "most_common": _most_common,
    },
}
# A regex match is a dict with the match methods on top.
_METHODS[_Match] = {
    **_METHODS[dict],
    "copy": _shallow_copy,
    "group": _match_group,
    "groups": lambda m, default=None: [default if m[i] is None else m[i] for i in range(1, m.count + 1)],
    "groupdict": lambda m: {name: m[name] for name in m.names},
    "start": lambda m, i=0: m.spans[_group_key(m, i)][0],
    "end": lambda m, i=0: m.spans[_group_key(m, i)][1],
    "span": lambda m, i=0: list(m.spans[_group_key(m, i)]),
}
_METHOD_KEYWORDS: dict[tuple[type, str], frozenset[str]] = {
    (list, "sort"): frozenset({"key", "reverse"}),
}
# Methods that take any keyword argument.
_ANY_KEYWORDS = frozenset({(str, "format")})
# Methods that take constant time, so they aren't charged for the receiver's size.
_CHEAP_METHODS = frozenset({"append", "pop", "get", "setdefault"})


def _format_field(value: Any, spec: str) -> str:
    match = _FORMAT_SPEC.fullmatch(spec)
    if match is None:
        raise ScriptError(f"Format spec {spec!r} is not allowed")
    width, precision = match.groups()
    if width is not None and int(width) > MAX_FORMAT_WIDTH:
        raise ScriptError(f"Format width over {MAX_FORMAT_WIDTH} is not allowed")
    if precision is not None and int(precision) > MAX_FORMAT_PRECISION:
        raise ScriptError(f"Format precision over {MAX_FORMAT_PRECISION} is not allowed")
    if spec and not isinstance(value, (int, float, str)):
        raise _err("TypeError", "Format specs only work on numbers and strings")
    try:
        return format(value, spec)
    except ValueError as e:
        raise _err("ValueError", str(e)) from None


# Control flow inside the interpreter. These are not script errors: `except` never sees them.


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


class _Return(Exception):
    def __init__(self, value: Any):
        self.value = value


class _Found(Exception):
    def __init__(self, value: Any):
        self.value = value


_RESERVED = frozenset({*_MODULES, "print"})
_ALLOWED_IMPORTS = frozenset(_MODULES)


@dataclass
class ScriptResult:
    value: Any
    has_value: bool
    printed: str
    printed_truncated: bool = False
    seed: int | None = None


class _Evaluator:
    def __init__(self, results: dict[str, Any] | None = None):
        self.ops = 0
        self.depth = 0
        self.scopes: list[dict[str, Any]] = []
        self.results = results or {}
        self._copies: dict[str, Any] = {}
        self.printed: list[str] = []
        self.printed_size = 0
        self.printed_truncated = False
        self.handling: list[ScriptRuntimeError] = []
        self._print = _Builtin("print", self.print, frozenset({"sep", "end"}))

    def tick(self, n: int = 1) -> None:
        self.ops += n
        if self.ops > LIMITS.max_ops:
            raise ScriptError("Script does too much work")

    def print(self, *values: Any, sep: Any = " ", end: Any = "\n") -> None:
        for v in values:
            _weight(v)
        text = _str_arg(sep).join(str(v) for v in values) + _str_arg(end)
        self.tick(len(text) // 8)
        room = LIMITS.max_printed - self.printed_size
        if room <= 0:
            self.printed_truncated = True
            return
        if len(text) > room:
            text = text[:room]
            self.printed_truncated = True
        self.printed.append(text)
        self.printed_size += len(text)

    # Names

    def lookup(self, name: str) -> Any:
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        if name in _CONSTANTS:
            return _CONSTANTS[name]
        if name in self.results and _RESULT_NAME.fullmatch(name):
            # Scripts get their own copy of a result, once, so nothing they do can reach the stored one
            if name not in self._copies:
                self._copies[name] = copy.deepcopy(self.results[name])
            return self._copies[name]
        if name == "print":
            return self._print
        if name in _BUILTINS:
            return _BUILTINS[name]
        if name in _MODULES:
            raise ScriptError(f"{name} is a module: call its functions, e.g. {name}.{next(iter(_MODULES[name]))}(...)")
        raise _err("NameError", f"name {name!r} is not defined")

    def _shadowed(self, name: str) -> bool:
        return any(name in scope for scope in self.scopes)

    def _check_name(self, name: str) -> str:
        if (name.startswith("_") and name != "_") or name in _RESERVED:
            raise ScriptError(f"Can't assign to {name!r}")
        return name

    def assign(self, target: ast.AST, value: Any) -> None:
        match target:
            case ast.Name(id=name):
                self.scopes[-1][self._check_name(name)] = value
            case ast.Tuple(elts=elts) | ast.List(elts=elts):
                if any(isinstance(e, ast.Starred) for e in elts):
                    raise ScriptError("Starred unpacking is not allowed")
                if not isinstance(value, (list, tuple)) or len(value) != len(elts):
                    raise _err("ValueError", f"Can't unpack that value into {len(elts)} names")
                for t, v in zip(elts, value):
                    self.assign(t, v)
            case ast.Subscript(value=container_node, slice=index):
                if isinstance(index, ast.Slice):
                    raise ScriptError("Slice assignment is not allowed")
                container = self.eval(container_node)
                key = self.eval(index)
                if isinstance(container, dict):
                    container[_key(key)] = value
                    _grown(container)
                elif isinstance(container, list):
                    if not _is_int(key):
                        raise _err("TypeError", "List indices must be integers")
                    try:
                        container[key] = value
                    except IndexError:
                        raise _err("IndexError", "list assignment index out of range") from None
                else:
                    raise _err("TypeError", "Only list items and dict keys can be assigned")
            case _:
                raise ScriptError(f"Can't assign to {type(target).__name__}")

    # Expressions

    def eval(self, node: ast.AST) -> Any:
        self.tick()
        match node:
            case ast.Constant(value=value):
                if value is None or (isinstance(value, (int, float, str)) and not isinstance(value, complex)):
                    return _check_size(value)
                raise ScriptError("Only numbers, strings, True, False and None are allowed")
            case ast.Name(id=name):
                return self.lookup(name)
            case ast.Attribute(value=ast.Name(id=module), attr=attr) if module in _MODULES and not self._shadowed(module):
                if attr in _MODULE_CONSTANTS.get(module, {}):
                    return _MODULE_CONSTANTS[module][attr]
                if attr in _MODULES[module]:
                    return _MODULES[module][attr]
                raise ScriptError(f"{module}.{attr} is not available")
            case ast.Attribute():
                raise ScriptError("Attributes are not allowed (only module functions and method calls)")
            case ast.BinOp(left=left, op=op, right=right):
                return self._binop(op, self.eval(left), self.eval(right))
            case ast.UnaryOp(op=op, operand=operand):
                fn = _UNARY_OPS.get(type(op))
                if fn is None:
                    raise ScriptError("Operator not allowed")
                value = self.eval(operand)
                return fn(value) if isinstance(op, ast.Not) else fn(_number(value))
            case ast.BoolOp(op=op, values=values):
                result: Any = None
                for v in values:
                    result = self.eval(v)
                    if isinstance(op, ast.And) and not result:
                        return result
                    if isinstance(op, ast.Or) and result:
                        return result
                return result
            case ast.Compare(left=left, ops=ops, comparators=comparators):
                a = self.eval(left)
                for op, comp in zip(ops, comparators):
                    b = self.eval(comp)
                    if not self._compare(op, a, b):
                        return False
                    a = b
                return True
            case ast.IfExp(test=test, body=body, orelse=orelse):
                return self.eval(body) if self.eval(test) else self.eval(orelse)
            case ast.List(elts=elts) | ast.Tuple(elts=elts):
                if len(elts) > LIMITS.max_sequence:
                    raise ScriptError("List too long")
                if any(isinstance(e, ast.Starred) for e in elts):
                    raise ScriptError("* unpacking is not allowed")
                return self._built([self.eval(e) for e in elts])
            case ast.Set(elts=elts):
                if any(isinstance(e, ast.Starred) for e in elts):
                    raise ScriptError("* unpacking is not allowed")
                return self._built(_set([self.eval(e) for e in elts]))
            case ast.Dict(keys=keys, values=values):
                out: dict[Any, Any] = {}
                for k, v in zip(keys, values):
                    if k is None:
                        raise ScriptError("** is not allowed")
                    out[_key(self.eval(k))] = self.eval(v)
                return self._built(out)
            case ast.JoinedStr(values=parts):
                return self._fstring(parts)
            case ast.Subscript(value=value, slice=index):
                return self._subscript(self.eval(value), index)
            case ast.ListComp(elt=elt, generators=gens) | ast.GeneratorExp(elt=elt, generators=gens):
                return self._built(self._collect(elt, gens))
            case ast.SetComp(elt=elt, generators=gens):
                return self._built(_set(self._collect(elt, gens)))
            case ast.DictComp(key=key, value=value, generators=gens):
                pairs: dict[Any, Any] = {}

                def emit_pair() -> None:
                    pairs[_key(self.eval(key))] = self.eval(value)
                    if len(pairs) > LIMITS.max_sequence:
                        raise ScriptError("Dict too large")

                self._comprehension(emit_pair, list(gens))
                return self._built(pairs)
            case ast.Call(func=func, args=args, keywords=keywords):
                return self._call(func, args, keywords)
            case ast.Lambda(args=args, body=body):
                params, defaults = self._params(args)
                return _Function("<lambda>", params, defaults, body, list(self.scopes), self, True)
            case _:
                raise ScriptError(f"{type(node).__name__} is not allowed")

    def _collect(self, elt: ast.expr, gens: list[ast.comprehension]) -> list[Any]:
        items: list[Any] = []

        def emit_item() -> None:
            items.append(self.eval(elt))
            if len(items) > LIMITS.max_sequence:
                raise ScriptError("List too long")

        self._comprehension(emit_item, list(gens))
        return items

    def _built(self, value: Any) -> Any:
        """Charges for a list or dict the script just built, and refuses an oversized one."""
        _check_size(value)
        self.tick(_weight(value))
        return value

    def _binop(self, op: ast.operator, a: Any, b: Any) -> Any:
        fn = _BIN_OPS.get(type(op))
        if fn is None:
            raise ScriptError(f"Operator {type(op).__name__} is not allowed")
        if isinstance(op, ast.Add) and isinstance(a, (str, list)) and type(a) is type(b):
            if len(a) + len(b) > (LIMITS.max_str if isinstance(a, str) else LIMITS.max_sequence):
                raise ScriptError("String too long" if isinstance(a, str) else "List too long")
            out = a + b
            self.tick(_weight(out))
            return out
        if isinstance(op, ast.Mult) and (isinstance(a, str) or isinstance(b, str)):
            text, n = (a, b) if isinstance(a, str) else (b, a)
            if not _is_int(n) or not isinstance(text, str):
                raise _err("TypeError", "A string can only be repeated by an integer")
            if len(text) * max(n, 0) > LIMITS.max_str:
                raise ScriptError("String too long")
            self.tick(len(text) * max(n, 0) // 8)
            return text * n
        if isinstance(op, ast.Mod) and isinstance(a, str):
            raise ScriptError("% formatting is not allowed; use an f-string")
        if isinstance(op, _BITWISE) and not (_is_int(a) and _is_int(b)):
            raise _err("TypeError", f"{type(op).__name__} only works on integers")
        a, b = _number(a), _number(b)
        if isinstance(op, ast.Pow):
            return _pow(a, b)
        if isinstance(op, ast.Mult) and isinstance(a, int) and isinstance(b, int):
            if a.bit_length() + b.bit_length() > LIMITS.max_int_bits:
                raise ScriptError("Number too large")
        try:
            return _check_size(fn(a, b))
        except (ZeroDivisionError, OverflowError, ValueError) as e:
            raise _as_runtime(e) from None

    def _compare(self, op: ast.cmpop, a: Any, b: Any) -> bool:
        if isinstance(op, (ast.In, ast.NotIn)):
            if not isinstance(b, (list, str, dict)):
                raise _err("TypeError", "`in` needs a list, string or dict on the right")
            if isinstance(b, str):
                found = _str_arg(a) in b
            elif isinstance(b, dict):
                found = _key(a) in b
            else:
                self.tick(_weight(a) + _weight(b))
                found = a in b
            return found if isinstance(op, ast.In) else not found
        if isinstance(op, (ast.Is, ast.IsNot)):
            singletons = (None, True, False)
            if not any(a is s for s in singletons) and not any(b is s for s in singletons):
                raise ScriptError("`is` only works with None, True or False; use ==")
            return (a is b) == isinstance(op, ast.Is)
        fn = _COMPARE_OPS.get(type(op))
        if fn is None:
            raise ScriptError("Comparison not allowed")
        if isinstance(a, (list, dict)) or isinstance(b, (list, dict)):
            self.tick(_weight(a) + _weight(b))
        try:
            return fn(a, b)
        except TypeError as e:
            raise _as_runtime(e) from None

    def _subscript(self, value: Any, index: ast.AST) -> Any:
        if isinstance(index, ast.Slice):
            if not isinstance(value, (list, tuple, str)):
                raise _err("TypeError", "Only lists and strings can be sliced")
            parts = [self.eval(p) if p is not None else None for p in (index.lower, index.upper, index.step)]
            if not all(p is None or _is_int(p) for p in parts):
                raise _err("TypeError", "Slice bounds must be integers")
            if parts[2] == 0:
                raise _err("ValueError", "slice step cannot be zero")
            out = value[slice(*parts)]
            if isinstance(out, list):
                self.tick(len(out))
            return out
        i = self.eval(index)
        if isinstance(value, dict):
            try:
                return value[_key(i)]
            except KeyError:
                raise _err("KeyError", repr(i)) from None
        if not isinstance(value, (list, tuple, str)):
            raise _err("TypeError", "Only lists, strings and dicts can be indexed")
        if not _is_int(i):
            raise _err("TypeError", "Index must be an integer")
        try:
            return value[i]
        except IndexError:
            raise _err("IndexError", "Index out of range") from None

    def _fstring(self, parts: list[ast.expr]) -> str:
        out: list[str] = []
        size = 0
        for part in parts:
            match part:
                case ast.Constant(value=str() as text):
                    pass
                case ast.FormattedValue(value=value, conversion=conversion, format_spec=spec):
                    if conversion not in (-1, ord("s")):
                        raise ScriptError("Only the !s conversion is allowed in f-strings")
                    spec_text = ""
                    if spec is not None:
                        if not all(isinstance(v, ast.Constant) and isinstance(v.value, str) for v in spec.values):
                            raise ScriptError("Format specs can't contain expressions")
                        spec_text = "".join(v.value for v in spec.values)
                    self.tick()
                    field = self.eval(value)
                    self.tick(_weight(field))
                    text = _format_field(field, spec_text)
                case _:
                    raise ScriptError("Unsupported f-string")
            size += len(text)
            if size > LIMITS.max_str:
                raise ScriptError("String too long")
            out.append(text)
        return "".join(out)

    # Functions

    def _params(self, a: ast.arguments) -> tuple[list[str], list[Any]]:
        if a.vararg or a.kwarg or a.kwonlyargs or a.posonlyargs:
            raise ScriptError("Functions take plain parameters only (no *args, **kwargs or keyword-only)")
        names = [p.arg for p in a.args]
        for n in names:
            if n.startswith("_"):
                raise ScriptError("Parameter names can't start with '_'")
            self._check_name(n)
        if len(set(names)) != len(names):
            raise ScriptError("Duplicate parameter names")
        defaults = [self.eval(d) for d in a.defaults]
        return names, defaults

    def call_function(self, fn: _Function, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        self.tick()
        params = fn.params
        if len(args) > len(params):
            raise _err("TypeError", f"{fn.name}() takes {len(params)} argument(s) but {len(args)} were given")
        bound = dict(zip(params, args))
        for k, v in kwargs.items():
            if k not in params:
                raise _err("TypeError", f"{fn.name}() got an unexpected keyword argument {k!r}")
            if k in bound:
                raise _err("TypeError", f"{fn.name}() got multiple values for {k!r}")
            bound[k] = v
        first_default = len(params) - len(fn.defaults)
        for i, p in enumerate(params):
            if p not in bound:
                if i < first_default:
                    raise _err("TypeError", f"{fn.name}() missing argument {p!r}")
                bound[p] = fn.defaults[i - first_default]
        if self.depth >= LIMITS.max_depth:
            raise ScriptError(f"Recursion too deep (over {LIMITS.max_depth} nested calls)")
        saved = self.scopes
        self.depth += 1
        self.scopes = fn.closure + [bound]
        try:
            if fn.is_lambda:
                return self.eval(fn.body)
            try:
                self.exec_block(fn.body)
            except _Return as r:
                return r.value
            except (_Break, _Continue):
                raise ScriptError("break/continue outside a loop") from None
            return None
        finally:
            self.scopes = saved
            self.depth -= 1

    def _call(self, func: ast.AST, args: list[ast.expr], keywords: list[ast.keyword]) -> Any:
        if any(isinstance(a, ast.Starred) for a in args):
            raise ScriptError("*args is not allowed")
        if any(kw.arg is None for kw in keywords):
            raise ScriptError("**kwargs is not allowed")
        if isinstance(func, ast.Attribute) and not (
            isinstance(func.value, ast.Name) and func.value.id in _MODULES and not self._shadowed(func.value.id)
        ):
            return self._method_call(func, args, keywords)
        fn = self.eval(func)
        if isinstance(fn, _Function):
            values = [self.eval(a) for a in args]
            kwargs = {kw.arg: self.eval(kw.value) for kw in keywords}
            return fn(*values, **kwargs)
        if not isinstance(fn, _Builtin):
            raise _err("TypeError", f"{type(fn).__name__} is not callable")
        if fn.fn in (_first, _FUNCS["any"], _FUNCS["all"]) and args and isinstance(args[0], ast.GeneratorExp):
            return self._lazy(fn, args, keywords)
        for kw in keywords:
            if kw.arg not in fn.keywords:
                raise ScriptError(f"Keyword argument {kw.arg!r} is not allowed for {fn.name}()")
        values = [self.eval(a) for a in args]
        kwargs = {kw.arg: self.eval(kw.value) for kw in keywords}
        return self._invoke(fn, values, kwargs)

    def _invoke(self, fn: _Builtin, values: list[Any], kwargs: dict[str, Any]) -> Any:
        if fn.fn is not _len:
            self.tick(sum(_weight(v) for v in (*values, *kwargs.values())))
        try:
            if fn.name == "math.factorial" and values and _is_int(values[0]) and values[0] > 1000:
                raise ScriptError("factorial argument too large")
            if fn.name in ("math.comb", "math.perm") and any(_is_int(v) and v > 100_000 for v in values):
                raise ScriptError("comb/perm arguments too large")
            result = _check_size(_norm(fn(*values, **kwargs)))
        except ScriptError:
            raise
        except _PY_ERRORS as e:
            raise _as_runtime(e) from None
        except statistics.StatisticsError as e:
            raise _err("ValueError", str(e)) from None
        self.tick(_weight(result))
        return result

    def _lazy(self, fn: _Builtin, args: list[ast.expr], keywords: list[ast.keyword]) -> Any:
        """`next(...)`, `any(...)` and `all(...)` on a generator stop at the first deciding item."""
        if keywords or len(args) > (2 if fn.fn is _first else 1):
            raise _err("TypeError", f"Wrong arguments for {fn.name}()")
        gen = args[0]
        assert isinstance(gen, ast.GeneratorExp)
        elt = gen.elt

        def emit() -> None:
            value = self.eval(elt)
            if fn.fn is _first:
                raise _Found(value)
            if fn.fn is _FUNCS["any"] and value:
                raise _Found(True)
            if fn.fn is _FUNCS["all"] and not value:
                raise _Found(False)

        try:
            self._comprehension(emit, list(gen.generators))
        except _Found as found:
            return found.value
        if fn.fn is _first:
            if len(args) == 2:
                return self.eval(args[1])
            raise _err("StopIteration", "next() found no item")
        return fn.fn is _FUNCS["all"]

    def _method_call(self, func: ast.Attribute, args: list[ast.expr], keywords: list[ast.keyword]) -> Any:
        attr = func.attr
        if attr.startswith("_"):
            raise ScriptError("Names starting with '_' are not allowed")
        target = self.eval(func.value)
        method = _METHODS.get(type(target), {}).get(attr)
        if method is None:
            raise ScriptError(f"{attr!r} is not an allowed method for {type(target).__name__}")
        allowed = _METHOD_KEYWORDS.get((type(target), attr), frozenset())
        for kw in keywords:
            if kw.arg not in allowed and (type(target), attr) not in _ANY_KEYWORDS:
                raise ScriptError(f"Keyword argument {kw.arg!r} is not allowed for .{attr}()")
        values = [self.eval(a) for a in args]
        kwargs = {kw.arg: self.eval(kw.value) for kw in keywords}
        if attr not in _CHEAP_METHODS:
            self.tick(len(target) if isinstance(target, (dict, list)) else _weight(target))
        self.tick(sum(_weight(v) for v in (*values, *kwargs.values())))
        try:
            result = _check_size(_norm(method(target, *values, **kwargs)))
        except ScriptError:
            raise
        except _PY_ERRORS as e:
            raise _as_runtime(e) from None
        self.tick(1 if attr in _CHEAP_METHODS else _weight(result))
        return result

    def _comprehension(self, emit: Callable[[], None], gens: list[ast.comprehension]) -> None:
        if not gens:
            emit()
            return
        gen, rest = gens[0], gens[1:]
        if gen.is_async:
            raise ScriptError("async comprehensions are not allowed")
        self._target_names(gen.target)
        for item in _iter(self.eval(gen.iter)):
            self.tick()
            scope: dict[str, Any] = {}
            self.scopes.append(scope)
            try:
                self._bind(gen.target, item, scope)
                if all(self.eval(cond) for cond in gen.ifs):
                    self._comprehension(emit, rest)
            finally:
                self.scopes.pop()

    def _target_names(self, target: ast.AST) -> list[str]:
        match target:
            case ast.Name(id=name):
                return [self._check_name(name)]
            case ast.Tuple(elts=elts) | ast.List(elts=elts):
                return [n for e in elts for n in self._target_names(e)]
        raise ScriptError("Comprehensions need simple loop variables")

    def _bind(self, target: ast.AST, value: Any, scope: dict[str, Any]) -> None:
        match target:
            case ast.Name(id=name):
                scope[name] = value
            case ast.Tuple(elts=elts) | ast.List(elts=elts):
                if not isinstance(value, (list, tuple)) or len(value) != len(elts):
                    raise _err("ValueError", "Can't unpack that item into the loop variables")
                for t, v in zip(elts, value):
                    self._bind(t, v, scope)

    # Statements

    def exec_block(self, statements: list[ast.stmt]) -> None:
        for stmt in statements:
            self.exec_stmt(stmt)

    def exec_stmt(self, stmt: ast.stmt) -> None:
        self.tick()
        match stmt:
            case ast.Expr(value=value):
                self.eval(value)
            case ast.Assign(targets=targets, value=value):
                result = self.eval(value)
                for t in targets:
                    self.assign(t, result)
            case ast.AnnAssign(target=target, value=value):
                if value is not None:
                    self.assign(target, self.eval(value))
            case ast.AugAssign(target=target, op=op, value=value):
                self._augassign(target, op, value)
            case ast.If(test=test, body=body, orelse=orelse):
                self.exec_block(body if self.eval(test) else orelse)
            case ast.For(target=target, iter=iterable, body=body, orelse=orelse):
                self._target_names(target)
                for item in _iter(self.eval(iterable)):
                    self.tick()
                    self.assign(target, item)
                    try:
                        self.exec_block(body)
                    except _Continue:
                        continue
                    except _Break:
                        break
                else:
                    self.exec_block(orelse)
            case ast.While(test=test, body=body, orelse=orelse):
                while self.eval(test):
                    self.tick()
                    try:
                        self.exec_block(body)
                    except _Continue:
                        continue
                    except _Break:
                        break
                else:
                    self.exec_block(orelse)
            case ast.Break():
                raise _Break()
            case ast.Continue():
                raise _Continue()
            case ast.Pass():
                pass
            case ast.FunctionDef(name=name, args=args, body=body, decorator_list=decorators):
                if decorators:
                    raise ScriptError("Decorators are not allowed")
                if getattr(stmt, "type_params", None):
                    raise ScriptError("Type parameters are not allowed")
                self._check_name(name)
                params, defaults = self._params(args)
                fn = _Function(name, params, defaults, body, [], self, False)
                self.assign(ast.Name(id=name), fn)
                # The closure is the scope chain where it was defined, so it can call itself
                fn.closure = list(self.scopes)
            case ast.Return(value=value):
                raise _Return(None if value is None else self.eval(value))
            case ast.Try(body=body, handlers=handlers, orelse=orelse, finalbody=finalbody):
                self._try(body, handlers, orelse, finalbody)
            case ast.Raise(exc=exc):
                raise self._raised(exc)
            case ast.Assert(test=test, msg=msg):
                if not self.eval(test):
                    raise _err("AssertionError", "" if msg is None else str(self.eval(msg)))
            case ast.Delete(targets=targets):
                for t in targets:
                    self._delete(t)
            case ast.Import(names=names) if all(a.name in _ALLOWED_IMPORTS and a.asname is None for a in names):
                pass
            case ast.ImportFrom(module=module, names=names, level=0) if module in _ALLOWED_IMPORTS:
                constants = _MODULE_CONSTANTS.get(module, {})
                for a in names:
                    if a.name in _MODULES[module]:
                        value = _MODULES[module][a.name]
                    elif a.name in constants:
                        value = constants[a.name]
                    else:
                        raise ScriptError(f"Can't import {a.name!r} from {module}")
                    self.scopes[-1][self._check_name(a.asname or a.name)] = value
            case ast.Import() | ast.ImportFrom():
                raise ScriptError(f"Only these modules can be imported: {', '.join(sorted(_ALLOWED_IMPORTS))}")
            case _:
                raise ScriptError(f"{type(stmt).__name__} is not allowed")

    def _augassign(self, target: ast.AST, op: ast.operator, value_node: ast.expr) -> None:
        match target:
            case ast.Name(id=name):
                current = self.lookup(name)
                self.assign(target, self._binop(op, current, self.eval(value_node)))
            case ast.Subscript(value=container_node, slice=index) if not isinstance(index, ast.Slice):
                container = self.eval(container_node)
                key = self.eval(index)
                if isinstance(container, dict):
                    k = _key(key)
                    if k not in container:
                        raise _err("KeyError", repr(key))
                    container[k] = self._binop(op, container[k], self.eval(value_node))
                elif isinstance(container, list):
                    if not _is_int(key):
                        raise _err("TypeError", "List indices must be integers")
                    try:
                        container[key] = self._binop(op, container[key], self.eval(value_node))
                    except IndexError:
                        raise _err("IndexError", "Index out of range") from None
                else:
                    raise _err("TypeError", "Only list items and dict keys can be assigned")
            case _:
                raise ScriptError(f"Can't assign to {type(target).__name__}")

    def _delete(self, target: ast.AST) -> None:
        match target:
            case ast.Name(id=name):
                scope = self.scopes[-1]
                if name not in scope:
                    raise _err("NameError", f"name {name!r} is not defined")
                del scope[name]
            case ast.Subscript(value=container_node, slice=index) if not isinstance(index, ast.Slice):
                container = self.eval(container_node)
                key = self.eval(index)
                try:
                    if isinstance(container, dict):
                        del container[_key(key)]
                    elif isinstance(container, list) and _is_int(key):
                        del container[key]
                    else:
                        raise _err("TypeError", "Only list items and dict keys can be deleted")
                except KeyError:
                    raise _err("KeyError", repr(key)) from None
                except IndexError:
                    raise _err("IndexError", "Index out of range") from None
            case _:
                raise ScriptError(f"Can't delete {type(target).__name__}")

    def _exception_names(self, node: ast.AST | None) -> list[str]:
        if node is None:
            return ["Exception"]
        nodes = node.elts if isinstance(node, ast.Tuple) else [node]
        names = []
        for n in nodes:
            if not isinstance(n, ast.Name) or n.id not in _EXC_PARENTS:
                raise ScriptError(f"except only takes these errors: {', '.join(_EXC_PARENTS)}")
            names.append(n.id)
        return names

    def _raised(self, exc: ast.AST | None) -> ScriptRuntimeError:
        if exc is None:
            if not self.handling:
                return _err("RuntimeError", "No active exception to re-raise")
            return self.handling[-1]
        match exc:
            case ast.Name(id=name) if name in _EXC_PARENTS:
                return _err(name, "")
            case ast.Call(func=ast.Name(id=name), args=args, keywords=[]) if name in _EXC_PARENTS and len(args) <= 1:
                message = "" if not args else self.eval(args[0])
                _weight(message)
                return _err(name, _check_size(str(message)))
        raise ScriptError(f"raise only takes these errors: {', '.join(_EXC_PARENTS)}")

    def _try(self, body, handlers, orelse, finalbody) -> None:
        for h in handlers:
            self._exception_names(h.type)
            if h.name is not None:
                self._check_name(h.name)
        try:
            try:
                self.exec_block(body)
            except (ScriptRuntimeError, *_PY_ERRORS) as e:
                err = _as_runtime(e)
                for h in handlers:
                    if any(_is_kind(err.kind, name) for name in self._exception_names(h.type)):
                        if h.name is not None:
                            self.scopes[-1][h.name] = err.message or err.kind
                        self.handling.append(err)
                        try:
                            self.exec_block(h.body)
                        finally:
                            self.handling.pop()
                        break
                else:
                    raise err from None
            else:
                self.exec_block(orelse)
        finally:
            self.exec_block(finalbody)

    def run(self, statements: list[ast.stmt]) -> ScriptResult:
        variables: dict[str, Any] = {}
        self.scopes.append(variables)
        value: Any = None
        last = statements[-1]
        try:
            for stmt in statements[:-1]:
                self.exec_stmt(stmt)
            if isinstance(last, ast.Expr):
                self.tick()
                value = self.eval(last.value)
            else:
                self.exec_stmt(last)
        except _Return:
            raise ScriptError("return outside a function") from None
        except (_Break, _Continue):
            raise ScriptError("break/continue outside a loop") from None
        has_value = isinstance(last, ast.Expr)
        if not has_value:
            value = {k: v for k, v in variables.items() if not isinstance(v, _CALLABLES)}
        self.tick(_weight(value))
        return ScriptResult(value, has_value, "".join(self.printed), self.printed_truncated)


def parse(text: str) -> list[ast.stmt]:
    if not isinstance(text, str) or not text.strip():
        raise ScriptError("Empty script")
    if len(text) > MAX_SCRIPT_CHARS:
        raise ScriptError(f"Script too long (over {MAX_SCRIPT_CHARS} characters)")
    try:
        tree = ast.parse(textwrap.dedent(text.strip("\n")).rstrip(), mode="exec")
    except SyntaxError as e:
        raise ScriptError(f"Syntax error: {e.msg} (line {e.lineno})") from e
    except (RecursionError, MemoryError, ValueError) as e:
        raise ScriptError("Script too complicated") from e
    if not tree.body:
        raise ScriptError("Empty script")
    _check_tree(tree)
    return tree.body


# Syntax refused anywhere in a script, checked before it runs (so even in a function that
# is never called).
_REFUSED_NODES: dict[type, str] = {
    ast.ClassDef: "class",
    ast.With: "with",
    ast.AsyncWith: "async with",
    ast.AsyncFunctionDef: "async def",
    ast.AsyncFor: "async for",
    ast.Await: "await",
    ast.Yield: "yield",
    ast.YieldFrom: "yield from",
    ast.Global: "global",
    ast.Nonlocal: "nonlocal",
    ast.NamedExpr: "the := operator",
    ast.Starred: "* unpacking",
    ast.TryStar: "except*",
    ast.Match: "match",
}


def _check_tree(tree: ast.AST) -> None:
    for node in ast.walk(tree):
        what = _REFUSED_NODES.get(type(node))
        if what is not None:
            raise ScriptError(f"{what} is not allowed (line {getattr(node, 'lineno', '?')})")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise ScriptError("Names starting with '_' are not allowed")


def run_script(text: str, results: dict[str, Any] | None = None) -> ScriptResult:
    """Runs a script without running any Python code.

    Args:
        text: One expression, e.g. `sum(math.floor(l / 10) * 100 for l in range(1, 51))`,
            or statements separated by newlines or `;`.
        results: Named JSON values from the agent's earlier tool calls (`r1`, `r2`, ...) the
            script may read. They are copied before use.

    Returns:
        The last expression's value (or the assigned variables when the script doesn't end
        with an expression), and anything it printed.

    Raises:
        ScriptError: The script uses something not allowed, hit a limit, or raised an
            error it didn't catch (`ScriptRuntimeError`).
    """
    statements = parse(text)
    _reset_random()
    try:
        result = _Evaluator(results).run(statements)
        if _RANDOM["used"]:
            result.seed = _RANDOM["seed"]
        return result
    except RecursionError:
        raise ScriptError("Script nested too deeply") from None
    except ScriptError:
        raise
    except _PY_ERRORS as e:
        raise _as_runtime(e) from None


def format_output(result: ScriptResult, max_chars: int = MAX_OUTPUT_CHARS) -> dict[str, str]:
    """The tool output: the result's repr and anything printed, each cut at `max_chars`, and
    the random seed when the script used randomness."""
    out: dict[str, str] = {}
    if result.printed:
        printed = result.printed
        if len(printed) > max_chars or result.printed_truncated:
            printed = f"{printed[:max_chars]}… (printed output truncated)"
        out["printed"] = printed
    quiet = result.printed and (not result.has_value or result.value is None)
    if not quiet:
        text = repr(result.value)
        if len(text) > max_chars:
            text = f"{text[:max_chars]}… (truncated, {len(text)} chars total)"
        out["result"] = text
    if result.seed is not None:
        out["random_seed"] = f"{result.seed} (start the script with random.seed({result.seed}) to repeat this run)"
    return out
