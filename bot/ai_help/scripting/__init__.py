"""The `compute` tool's script language: an interpreter (`lang.py`) that runs no real
Python, and a pool of worker processes (`pool.py`, `worker.py`) that runs it outside the
bot's process so a long script never blocks an event loop.

`lang.py` and `worker.py` use only the standard library: the worker starts with
`python -I` and imports `lang` by file path, not through the `bot` package.
"""
