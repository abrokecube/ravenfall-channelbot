"""Base class for async tests, with asyncio debug mode off.

`unittest.IsolatedAsyncioTestCase` always runs its loop in debug mode. Debug
mode captures a stack trace for every callback the loop schedules, and each
frame of it stats its source file. aiosqlite schedules a callback for every
query, so on Windows this made the async tests several times slower (a
`test_control` test went from 0.15 s to 0.75 s).

Set `ASYNC_TEST_DEBUG=1` to turn debug mode back on, for example to find out
where an unawaited coroutine or a slow callback comes from.
"""

import os
import unittest

ASYNC_DEBUG = os.environ.get("ASYNC_TEST_DEBUG", "") not in ("", "0")


class AsyncTestCase(unittest.IsolatedAsyncioTestCase):
    def _setupAsyncioRunner(self):
        super()._setupAsyncioRunner()
        # get_loop() creates the loop and applies the runner's debug=True,
        # so turning it off afterwards sticks.
        self._asyncioRunner.get_loop().set_debug(ASYNC_DEBUG)
