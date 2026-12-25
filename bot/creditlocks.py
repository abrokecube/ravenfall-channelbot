"""Locks that keep a user from spending the same credits twice.

`credit_locks[user_id]` is held from checking a balance until the credits are taken:

    async with credit_locks[user_id] as user_id:
        ...

Use the id it gives back for everything inside. A Kick user's id changes once, when
their Ravenfall account turns out to be linked to a Twitch login (bot/identity.py), and
the lock follows: `alias` makes the old id stand for the new one, so both share a lock.

A plain `asyncio.Lock` belongs to one event loop. Commands, redeems and merges run on
several loops, so these work across them.
"""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator


@dataclass
class _Entry:
    held: bool = False
    pins: int = 0
    waiters: deque[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = field(default_factory=deque)


class _Hold:
    """One use of a user's lock."""

    def __init__(self, locks: CreditLocks, key: str):
        self._locks = locks
        self._asked = key
        self._key: str | None = None

    async def __aenter__(self) -> str:
        self._key = await self._locks._acquire(self._asked)
        return self._key

    async def __aexit__(self, *_exc) -> None:
        self._locks._release(self._key)


class CreditLocks:
    def __init__(self):
        self._mutex = threading.Lock()  # never held across an await
        self._entries: dict[str, _Entry] = {}
        self._aliases: dict[str, str] = {}

    def __getitem__(self, user_id: str | int) -> _Hold:
        return _Hold(self, str(user_id))

    def current(self, user_id: str | int) -> str:
        """The id `user_id` goes by now: itself, unless it was merged into another."""
        key = str(user_id)
        return self._aliases.get(key, key)

    def set_alias(self, old: str | int, new: str | int | None) -> None:
        """Make `old` stand for `new`, or for itself again with None."""
        with self._mutex:
            if new is None or str(new) == str(old):
                self._aliases.pop(str(old), None)
            else:
                self._aliases[str(old)] = str(new)

    async def _acquire(self, asked: str) -> str:
        loop = asyncio.get_running_loop()
        waited: tuple[str, _Entry] | None = None
        while True:
            with self._mutex:
                # Read again after each wait: the id may have been merged meanwhile
                key = self._aliases.get(asked, asked)
                if waited is not None and waited[0] != key and not waited[1].held:
                    self._wake(*waited)  # this wait's turn goes to the next one there
                entry = self._entries.setdefault(key, _Entry())
                if not entry.held:
                    entry.held = True
                    return key
                future: asyncio.Future[None] = loop.create_future()
                (entry.waiters.append if waited is None else entry.waiters.appendleft)((loop, future))
            waited = (key, entry)
            try:
                await future
            except asyncio.CancelledError:
                with self._mutex:
                    try:
                        entry.waiters.remove((loop, future))
                    except ValueError:
                        # Already woken, so somebody else has to be
                        if not entry.held:
                            self._wake(key, entry)
                raise

    def _release(self, key: str) -> None:
        with self._mutex:
            entry = self._entries[key]
            entry.held = False
            self._wake(key, entry)

    def _wake(self, key: str, entry: _Entry) -> None:
        while entry.waiters:
            loop, future = entry.waiters.popleft()
            try:
                loop.call_soon_threadsafe(_finish, future)
                return
            except RuntimeError:
                continue  # that loop has closed
        if not entry.pins and self._entries.get(key) is entry:
            del self._entries[key]

    def pin(self, user_id: str | int) -> str:
        """Keep the user's id from being merged until `unpin`, without holding their lock.

        For work that remembers the id for minutes, like an exchange. Returns the id to
        use, and to unpin.
        """
        with self._mutex:
            key = self._aliases.get(str(user_id), str(user_id))
            self._entries.setdefault(key, _Entry()).pins += 1
            return key

    def unpin(self, key: str) -> None:
        with self._mutex:
            entry = self._entries.get(key)
            if entry is None or not entry.pins:
                return
            entry.pins -= 1
            if not entry.held:
                self._wake(key, entry)

    @contextmanager
    def frozen(self, *user_ids: str | int) -> Iterator[bool]:
        """Hold the locks of all of `user_ids` at once, without waiting for them.

        Gives False, holding nothing, when one of them is held or pinned.
        """
        keys = {str(u) for u in user_ids}
        with self._mutex:
            entries = [self._entries.get(k) for k in keys]
            ok = not any(e is not None and (e.held or e.pins) for e in entries)
            if ok:
                for key in keys:
                    self._entries.setdefault(key, _Entry()).held = True
        try:
            yield ok
        finally:
            if ok:
                for key in keys:
                    self._release(key)


def _finish(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


credit_locks = CreditLocks()
