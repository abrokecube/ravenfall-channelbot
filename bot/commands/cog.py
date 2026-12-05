from __future__ import annotations
from typing import TYPE_CHECKING, Sequence
if TYPE_CHECKING:
    from .event_manager import EventManager

import logging

from .enums import Dispatcher, Prefixes, prefixes_to_dispatchers

LOGGER = logging.getLogger(__name__)

class Cog:
    help_doc: str | None = None
    # The dispatchers every @command in this cog is registered on unless the
    # command passes prefixes=/dispatchers= itself. Defaults to `!` only, so
    # existing cogs are unchanged. Ported helper cogs set this to
    # `Prefixes.HELPER` (or `Prefixes.BOTH`) instead of flagging each command.
    default_dispatchers: Prefixes | Dispatcher | Sequence[Prefixes | Dispatcher] = Prefixes.COMMAND

    def __init__(self, event_manager: EventManager):
        self.event_manager = event_manager
        self.global_context = event_manager.global_context
        self.g_ctx = event_manager.global_context
        self.name = self.__class__.__name__
        self.listeners = []
        default_dispatchers = list(prefixes_to_dispatchers(self.default_dispatchers))

        for attr_name in dir(self):
            attr = getattr(self, attr_name)
            listener_dispatcher: Dispatcher | None = getattr(attr, "_listener_dispatcher", None)
            if not listener_dispatcher:
                continue

            # @command() sets `_listener_dispatchers` (None means "use the cog
            # default"). Other listeners (on_message, on_twitch_redeem, ...)
            # have no such attribute and keep their own dispatcher.
            is_command = hasattr(attr, "_listener_dispatchers")
            declared = getattr(attr, "_listener_dispatchers", None)
            if is_command and declared is None:
                expected_dispatchers = list(default_dispatchers)
            elif declared is not None:
                expected_dispatchers = list(declared)
            else:
                expected_dispatchers = [listener_dispatcher]
            if not expected_dispatchers:
                expected_dispatchers = [listener_dispatcher]

            d = event_manager.dispatchers.get(expected_dispatchers[0], None)
            if not d:
                LOGGER.warning(
                    f"Cog {self.name}: Listener '{attr_name}' could not be added. "
                    f"The event manager does not have a '{expected_dispatchers[0].name}' dispatcher registered."
                )
                continue

            init_params = getattr(attr, "_listener_init_params", {})
            listener_cls = getattr(attr, "_listener_class", None) or d._func_listener
            if is_command:
                init_params = {**init_params, "expected_dispatchers": tuple(expected_dispatchers)}
            new_listener = listener_cls(attr, **init_params)
            self.listeners.append(new_listener)
            new_listener.cog = self

    async def setup(self):
        """Called when cog is being added"""
        pass

    async def stop(self):
        """Called when cog is being removed"""
        pass

if __name__ == '__main__':
    c = Cog()
