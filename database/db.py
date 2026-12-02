# db.py
from sqlalchemy.ext.asyncio import create_async_engine

DATABASE_URL = "sqlite+aiosqlite:///data.db"  # use aiosqlite for SQLite

# sqlite3 gives up on a locked database after 5 seconds by default. Wait longer,
# so a write that queues behind another one finishes instead of failing.
engine = create_async_engine(DATABASE_URL, connect_args={"timeout": 30})
