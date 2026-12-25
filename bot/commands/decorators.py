from dataclasses import dataclass
from typing import List, Callable, Type, Sequence
from .enums import EventCategory, EventSource, Dispatcher, BucketType, Prefixes, prefixes_to_dispatchers
from .modals import MetaFilter
from .cooldown import Cooldown
from .converters import BaseConverter
from .checks import BaseCheck, FunctionCheck
from .events import BaseEvent, KickRedemptionEvent, TwitchRedemptionEvent, MessageEvent
from .global_context import GlobalContext
from .listeners import LambdaListener, GenericListener

# Matchers

def _meta_filter_decorator(
    meta_filter: MetaFilter,
    listener_cls: type[GenericListener] = GenericListener, 
    dispatcher_type: Dispatcher = Dispatcher.Generic):
    def decorator(func):
        func._listener_meta_filter = meta_filter
        func._listener_dispatcher = dispatcher_type
        func._listener_class = listener_cls
        return func
    return decorator

def _lambda_filter_decorator(
    event_types: list[type[BaseEvent]], 
    match_fn: Callable[[BaseEvent], bool], 
    listener_cls: type[LambdaListener] = LambdaListener, 
    dispatcher_type: Dispatcher = Dispatcher.Generic):
    def decorator(func):
        func._listener_init_params = {
            "event_types": event_types,
            "match_fn": match_fn
        }
        func._listener_dispatcher = dispatcher_type
        func._listener_class = listener_cls
        return func
    return decorator

# def on_message(*, platforms: list[EventSource] | None=None):
#     _sources = []
#     if platforms:
#         _sources = tuple(platforms)
#     meta_filter = MetaFilter(
#         (EventCategory.Message,), True, 
#         _sources, bool(platforms)            
#     )
#     return _meta_filter_decorator(meta_filter)

def on_match(event_types: type[BaseEvent] | list[type[BaseEvent]], match_fn: Callable[[BaseEvent], bool]):
    if not isinstance(event_types, list):
        event_types = [event_types]
    return _lambda_filter_decorator(event_types, match_fn)

def on_message(match_fn: Callable[[MessageEvent], bool]):
    return _lambda_filter_decorator(
        [MessageEvent], match_fn, dispatcher_type=Dispatcher.Generic
    )

@dataclass(frozen=True)
class RedeemRules:
    """What bot/kick/rewards.py has to know about a redeem handler. Twitch's redeems don't use it."""

    # Seconds after which it's refunded instead of run, None for never
    max_age: float | None = 3600.0
    # Whether nothing can have been given if the bot stopped while the handler ran. Then the points
    # go back. Otherwise a person has to look.
    refund_after_crash: bool = False
    # Handlers with the same name here run one at a time in a town. "" for one of its own.
    lane: str = ""


def on_twitch_redeem(
    match_fn: Callable[[TwitchRedemptionEvent | KickRedemptionEvent], bool], *,
    max_age: float | None = RedeemRules.max_age, refund_after_crash: bool = RedeemRules.refund_after_crash,
    lane: str = RedeemRules.lane,
):
    """Handle a channel reward, on Twitch and on Kick.

    `match_fn` may only look at the event's `redeem_name`: on Kick it's also asked about rewards
    nobody has redeemed. The other arguments are for Kick, see `RedeemRules`. There, a handler that
    returns without `fulfill()` or `cancel()` has fulfilled the redemption.
    """
    decorate = _lambda_filter_decorator(
        [TwitchRedemptionEvent, KickRedemptionEvent], match_fn, dispatcher_type=Dispatcher.TwitchRedeem
    )

    def decorator(func):
        func._redeem_rules = RedeemRules(max_age, refund_after_crash, lane)
        return decorate(func)
    return decorator

def command(
    name: str | None = None, short_help: str | None = None, help: str | None = None,
    aliases: List[str] = [], verifier: Callable = None, hidden: bool = False,
    available: Callable[[GlobalContext, MessageEvent], bool] | None = None,
    prefixes: Prefixes | Dispatcher | Sequence[Prefixes | Dispatcher] | None = None,
    dispatchers: Prefixes | Dispatcher | Sequence[Prefixes | Dispatcher] | None = None,
    **kwargs):
    """Declare a chat command.

    Args:
        name: The command name; defaults to the function name.
        short_help: One-line help, defaulting to the docstring's summary.
        help: Long help, defaulting to the docstring's description.
        aliases: Other names the command answers to.
        verifier: Optional verification function.
        hidden: Hide the command from help listings.
        available: Says whether a message can run the command. Where it can't, the bot
            stays silent, as if the command didn't exist.
        prefixes: The prefix(es) the command answers on: `Prefixes.COMMAND`
            (default, `!`), `Prefixes.HELPER` (`?`) or `Prefixes.BOTH`. A cog's
            `default_dispatchers` applies when this is None.
        dispatchers: Alias of `prefixes` that takes `Dispatcher` ids instead.
    """
    if prefixes is None:
        prefixes = dispatchers
    dispatcher_ids = (
        prefixes_to_dispatchers(prefixes) if prefixes is not None else None
    )

    def decorator(func):
        kwargs.update({
            "name": name,
            "short_help": short_help,
            "help": help,
            "aliases": aliases,
            "verifier": verifier,
            "hidden": hidden,
            "available": available,
        })
        func._listener_init_params = kwargs
        func._listener_meta_filter = MetaFilter(
            (EventCategory.Message,), True,
            [], False
        )
        func._listener_dispatcher = Dispatcher.Command
        func._listener_dispatchers = dispatcher_ids
        return func
    return decorator

# Add-ons

def cooldown(rate: int, per: float, type: BucketType | List[BucketType] = BucketType.USER):
    """Decorator to apply a cooldown to a command.
    
    Args:
        rate: Number of uses allowed.
        per: Time period in seconds.
        type: The bucket type for the cooldown.
    """
    def decorator(func):
        func._listener_cooldown = Cooldown(rate, per, type)
        return func
    return decorator

def parameter(
    name: str, aliases: str | List[str] = [],
    greedy: bool = False, hidden: bool = False,
    help: str = None, regex: str = None,
    display_name: str = None, converter: BaseConverter | type[BaseConverter] | None = None,
    raw: bool = False,
    ):
    """Decorator to configure a command parameter.
    
    Args:
        name: The name of the parameter to configure.
        aliases: Optional alias or list of aliases for the parameter.
        greedy: If True, the parameter will consume all remaining input as a single string.
        hidden: If True, the parameter will be hidden from help documentation.
        help: Help text for the parameter.
        regex: Regex pattern to match for this parameter.
        raw: If True, the parameter takes the rest of the message exactly as
            typed (quotes and spacing kept), and nothing after its start is
            parsed as a flag. Implies greedy.
    """
    def decorator(func):
        if not hasattr(func, '_listener_command_params'):
            func._listener_command_params = {}
        func._listener_command_params[name] = {
            'aliases': aliases,
            'greedy': greedy or raw,
            'raw': raw,
            'hidden': hidden,
            'help': help,
            'regex': regex,
            'display_name': display_name,
            'converter': converter
        }
        return func
    return decorator

def verification(verifier_func):
    """Decorator to add a verification function to a command.
    
    The verifier function should accept (ctx, *args, **kwargs) matching the command's signature.
    It should return True (pass), False (fail), or a string (fail with message).
    """
    def decorator(func):
        func._listener_command_verifier = verifier_func
        return func
    return decorator

CheckFunc = Callable[[BaseEvent], bool]
def checks(*predicates: CheckFunc | BaseCheck | Type[BaseCheck]):
    """Decorator to add checks to a command.
    
    Args:
        *predicates: One or more functions or Check classes/instances.
    """
    def decorator(func):
        if not hasattr(func, '_listener_command_checks'):
            func._listener_command_checks = []
        
        processed_checks = []
        for p in predicates:
            if isinstance(p, type) and issubclass(p, BaseCheck):
                processed_checks.append(p())
            elif isinstance(p, BaseCheck):
                processed_checks.append(p)
            else:
                processed_checks.append(FunctionCheck(p))
                
        func._listener_command_checks.extend(processed_checks)
        return func
    return decorator
