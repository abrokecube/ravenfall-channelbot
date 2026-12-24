"""The bot's private HTTP server: its metrics, and the helpers for ravenfall-dashboard and
borkedstream-server. It runs on the main event loop.

- `GET /metrics`: the bot's own metrics.
- `GET /helpers/towns`: each town's desync and the helpers' item count, without any account.
- `POST /helpers/command`: one of the helpers' `?` commands (bot/helpers/commands.py). It needs
  `Authorization: Bearer <HELPER_COMMAND_TOKEN>`, and is off (403) while there's no token.
"""

import asyncio
import hmac
import json
import logging
import time

from aiohttp import web

from .config import get_settings
from .helpers.actions import ActionResult
from .helpers.commands import run_command
from .helpers.registry import StockUnknown
from .prom_metrics import MetricsManager
from .ravenfallmanager import RFChannelManager

LOGGER = logging.getLogger(__name__)

MAX_BODY_BYTES = 4096
# The dashboard gives up after 120 s
COMMAND_ANSWER_SECONDS = 95


def _failed(status: int, message: str) -> web.Response:
    return web.json_response({"ok": False, "message": message}, status=status)

class SomeEndpoints:
    def __init__(self, rfmanager: 'RFChannelManager', chat_manager: 'ChatManager', host: str = '0.0.0.0', port: int = 8080):
        self.rfmanager = rfmanager
        self.chat_manager = chat_manager
        self.host = host
        self.port = port
        self.app = web.Application(client_max_size=MAX_BODY_BYTES)
        self._commands: set[asyncio.Task] = set()  # keeps the ones nobody waits for any more alive
        self.app.add_routes([
            web.get('/metrics', self.handle_metrics),
            web.get('/helpers/towns', self.handle_helper_towns),
            web.post('/helpers/command', self.handle_helper_command),
            # web.get('/api/chat/stream', self.handle_stream),
            # web.get('/api/chat/rooms/{room}/history', self.handle_history),
            # web.post('/api/chat/rooms/{room}/send', self.handle_send),
        ])
        self.metrics_manager = MetricsManager(self.rfmanager)

    async def start(self):
        runner = web.AppRunner(self.app)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        await site.start()
        LOGGER.info(f"Endpoints listening on http://{self.host}:{self.port}")

    async def handle_metrics(self, request: web.Request):
        metrics = await self.metrics_manager.get_metrics()
        return web.Response(text=metrics, content_type='text/plain')

    async def handle_helper_towns(self, request: web.Request):
        """Each town's desync and item count, null while they aren't known."""
        source = self.rfmanager.helper_source

        async def known(read) -> dict:
            try:
                return await read()
            except StockUnknown as e:
                LOGGER.warning(f"The helpers' data for /helpers/towns isn't known: {e}")
            except Exception:
                LOGGER.exception("Couldn't read the helpers' data for /helpers/towns")
            return {}

        desyncs, counts = await asyncio.gather(known(source.town_desyncs), known(source.item_counts))
        return web.json_response({
            "towns": {
                town.channel_id: {
                    "desync_s": desyncs.get(town.channel_id), "item_count": counts.get(town.channel_id),
                }
                for town in self.rfmanager.channels
            },
            "last_updated": source.desync_read_at,
        })

    async def handle_helper_command(self, request: web.Request):
        token = get_settings().helper_command_token
        if not token:
            return _failed(403, "Commands are off: the bot has no HELPER_COMMAND_TOKEN.")
        scheme, _, given = request.headers.get("Authorization", "").partition(" ")
        # As bytes: compare_digest takes no text with other than ASCII characters
        given = given.strip().encode("utf-8", "surrogateescape")
        if not hmac.compare_digest(given, token.encode()) or scheme.lower() != "bearer":
            return _failed(401, "Wrong token.")
        try:
            body = json.loads(await request.read())
            channel_id, text = body["channel_id"], body["text"]
        except web.HTTPRequestEntityTooLarge:
            return _failed(400, "The request is too long.")
        except (ValueError, KeyError, TypeError, RecursionError):
            return _failed(400, 'Send {"channel_id": "...", "text": "..."}.')
        if not isinstance(channel_id, str) or not isinstance(text, str) or not text.strip():
            return _failed(400, "channel_id and text have to be text.")
        channel = self.rfmanager.get_channel(channel_id=channel_id)
        if channel is None:
            return _failed(404, "The bot has no such town.")

        # A task, so that a caller that hangs up doesn't stop a command halfway
        task = asyncio.create_task(self._run_helper_command(channel, text))
        self._commands.add(task)
        task.add_done_callback(self._commands.discard)
        done, _ = await asyncio.wait({task}, timeout=COMMAND_ANSWER_SECONDS)
        if done:
            result = task.result()
        else:
            result = ActionResult(True, "Still working on it. Don't send it again.")
        return web.json_response({"ok": result.ok, "message": result.message})

    async def _run_helper_command(self, channel, text: str) -> ActionResult:
        started = time.monotonic()
        try:
            result = await run_command(channel, text)
        except Exception:
            LOGGER.exception(f"[{channel.channel_name}] Helper command {text[:200]!r} failed")
            result = ActionResult(False, "Something went wrong. It may have been carried out anyway.")
        LOGGER.info(
            f"[{channel.channel_name}] Helper command {text[:200]!r} took {time.monotonic() - started:.1f} s: "
            f"{'ok' if result.ok else 'failed'}, {result.message!r}"
        )
        return result

    # async def handle_stream(self, request: web.Request):
    #     ws = web.WebSocketResponse()
    #     await ws.prepare(request)
    #     await self.chat_manager.register_websocket(ws)

    #     try:
    #         async for _ in ws:
    #             pass
    #     finally:
    #         await self.chat_manager.unregister_websocket(ws)

    #     return ws

    # async def handle_history(self, request: web.Request):
    #     room_name = request.match_info['room']
    #     room = self.chat_manager.get_room(room_name)
    #     history = await room.get_history()
        
    #     data = []
    #     for msg in history:
    #         m_dict = {
    #             'id': msg.id,
    #             'room': msg.room_name,
    #             'content': msg.content,
    #             'author': msg.author,
    #             'timestamp': msg.timestamp.isoformat()
    #         }
    #         data.append(m_dict)
            
    #     return web.json_response(data)

    # async def handle_send(self, request: web.Request):
    #     room_name = request.match_info['room']
    #     try:
    #         data = await request.json()
    #         author = data.get('author', 'Anonymous')
    #         content = data.get('content')
    #         reply_to_id = data.get('reply_to_id')
    #         auth_key = data.get('auth_key')
            
    #         if not content:
    #             return web.Response(status=400, text="Missing content")

    #         msg = await self.chat_manager.send_message(room_name, author, content, reply_to_id, auth_key)
            
    #         return web.json_response({
    #             'status': 'ok',
    #             'message_id': msg.id
    #         })
    #     except Exception as e:
    #         LOGGER.error(f"Error sending message: {e}")
    #         return web.Response(status=500, text=str(e))
