"""The bot's own Kick connection (docs/kick.md): logins, sending chat and receiving it.

- `connection.py`: `KickConnection`, which owns the rest and is what the bot uses.
- `api.py`: the HTTP calls and their errors.
- `auth.py`, `login.py`, `store.py`: tokens, the login page, and where logins are saved.
- `sending.py`, `text.py`: each channel's queue, and splitting long messages.
- `subscriptions.py`: asking Kick to send us chat.
- `receiver.py`, `messages.py`: what Kick sent, on its way from the site (`web/kick.py`).
- `events.py`: what the bot and the site both need to know about those events.
"""
