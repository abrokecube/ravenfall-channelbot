from typing import Dict, Any, List, Optional, Union
from uuid import UUID
from .message_builders import (
    RavenBotMessageBuilder,
    RavenfallMessageBuilder,
    SenderBuilder,
    RecipientBuilder
)

class RavenBotTemplates:
    """Predefined templates for RavenBot messages."""
    
    @staticmethod
    def auto_raid_status(
        sender: Dict[str, Any],
        correlation_id: Optional[Union[str, UUID]] = None
    ) -> str:
        return RavenBotMessageBuilder(
            sender=sender,
            content="status",
            identifier="raid_auto",
            correlation_id=correlation_id
        ).build()

    @staticmethod
    def auto_join_raid(
        sender: Dict[str, Any],
        count: int = 2147483647,
        correlation_id: Optional[Union[str, UUID]] = None
    ) -> str:
        content = "on"
        if count != 2147483647:
            content = f"{count}"
        return RavenBotMessageBuilder(
            sender=sender,
            identifier="raid_auto",
            correlation_id=correlation_id,
            content=content
        ).build()
    
    @staticmethod
    def stream_quest_status(
        sender: Dict[str, Any],
        correlation_id: Optional[Union[str, UUID]] = None
    ) -> str:
        return RavenBotMessageBuilder(
            sender=sender,
            content="stream",
            identifier="quest_command",
            correlation_id=correlation_id
        ).build()

    @staticmethod
    def sail(
        sender: Dict[str, Any],
        correlation_id: Optional[Union[str, UUID]] = None
    ) -> str:
        return RavenBotMessageBuilder(
            sender=sender,
            identifier="ferry_enter",
            correlation_id=correlation_id
        ).build()

    @staticmethod
    def sail_to(
        sender: Dict[str, Any],
        island_name: str,
        correlation_id: Optional[Union[str, UUID]] = None
    ) -> str:
        return RavenBotMessageBuilder(
            sender=sender,
            identifier="ferry_travel",
            content=island_name,
            correlation_id=correlation_id
        ).build()

    @staticmethod
    def gift_item(
        sender: Dict[str, Any],
        recipient_user_name: str,
        item_name: str,
        item_count: Optional[int] = 1,
        correlation_id: Optional[Union[str, UUID]] = None,
        return_dict: bool = False
    ) -> Union[str, Dict[str, Any]]:
        a = RavenBotMessageBuilder(
            sender=sender,
            identifier="gift_item",
            correlation_id=correlation_id,
            content=f"{recipient_user_name} {item_name} {item_count}"
        )
        if return_dict:
            return a.build_dict()
        return a.build()
    
    @staticmethod
    def query_item_count(
        sender: Dict[str, Any],
        item_name: str,
        correlation_id: Optional[Union[str, UUID]] = None,
        return_dict: bool = False
    ):
        a = RavenBotMessageBuilder(
            sender=sender,
            identifier="get_item_count",
            correlation_id=correlation_id,
            content=f"{item_name}"
        )
        if return_dict:
            return a.build_dict()
        return a.build()
    
    @staticmethod
    def query_resources(
        sender: Dict[str, Any],
        correlation_id: Optional[Union[str, UUID]] = None,
        return_dict: bool = False
    ):
        a = RavenBotMessageBuilder(
            sender=sender,
            identifier="player_resources",
            correlation_id=correlation_id,
        )
        if return_dict:
            return a.build_dict()
        return a.build()

    @staticmethod
    def inspect(
        username: str,
        correlation_id: Optional[Union[str, UUID]] = None,
        return_dict: bool = False,
    ):
        sender = SenderBuilder(
            username=username.lower(),
            display_name=username.lower(),
        )
        a = RavenBotMessageBuilder(
            sender=sender.build(),
            identifier="inspect",
            correlation_id=correlation_id,
        )
        if return_dict:
            return a.build_dict()
        return a.build()
    
    @staticmethod
    def observe(
        username: str,
        correlation_id: Optional[Union[str, UUID]] = None,
        sender: Optional[Dict[str, Any]] = None,
    ):
        """Point the camera at a player or island; the game reads the target from the sender.

        Pass the player's recorded `sender` data when there is some: the game
        copies the sender onto the player, so a bare one blanks their badges.
        """
        if sender is None:
            sender = SenderBuilder(
                username=username.lower(),
                display_name=username.lower(),
            ).build()
        a = RavenBotMessageBuilder(
            sender=sender,
            identifier="observe",
            correlation_id=correlation_id,
        )
        return a.build()

    @staticmethod
    def set_player_scale(
        username: str,
        scale: float,
        correlation_id: Optional[Union[str, UUID]] = None,
        sender: Optional[Dict[str, Any]] = None,
    ):
        """Scale a player's character, as RavenBot's !big (3) and !small (0.25) do.

        The game scales the message's sender, so the target goes there. Pass the
        player's recorded `sender` data when there is some: the game copies the
        sender onto the player, so a bare one blanks their badges and colour.
        """
        if sender is None:
            sender = SenderBuilder(
                username=username.lower(),
                display_name=username.lower(),
            ).build()
        a = RavenBotMessageBuilder(
            sender=sender,
            identifier="set_player_scale",
            content=float(scale),
            correlation_id=correlation_id,
        )
        return a.build()


    @staticmethod
    def train(
        sender: Dict[str, Any],
        skill: str,
        correlation_id: Optional[Union[str, UUID]] = None,
        return_dict: bool = False
    ):
        skill = skill.lower()
        if skill == "alchemy":
            skill = "brewing"
        
        identifier = ""
        content = {}
        match skill:
            case "sailing":
                identifier = "ferry_enter"
            case "attack" | "defense" | "strength" | "all" | "magic" | "ranged" | "healing" | "health":
                identifier = "task"
                content = {
                    "Task": "Fighting",
                    "Arguments": [skill]
                }
            case "woodcutting" | "fishing" | "mining" | "crafting" | "cooking" | "farming" | "gathering" | "brewing":
                identifier = "task"
                content = {
                    "Task": skill.capitalize(),
                    "Arguments": []
                }
            case _:
                raise ValueError("Invalid skill")

        a = RavenBotMessageBuilder(
            sender=sender,
            identifier=identifier,
            content=content,
            correlation_id=correlation_id
        )
        if return_dict:
            return a.build_dict()
        return a.build()

    @staticmethod
    def tower_command(
        sender: Dict[str, Any],
        arguments: str,
        correlation_id: Optional[Union[str, UUID]] = None,
    ) -> str:
        """`!tower <arguments>` as RavenBot sends it: what followed `!tower`, as a JSON string."""
        return RavenBotMessageBuilder(
            sender=sender,
            identifier="tower_command",
            content=arguments,
            correlation_id=correlation_id,
        ).build()

    @staticmethod
    def command(
        sender: Dict[str, Any],
        identifier: str,
        content: Any = None,
        correlation_id: Optional[Union[str, UUID]] = None,
    ) -> str:
        """Any game command: the identifier and content RavenBot sends for it."""
        return RavenBotMessageBuilder(
            sender=sender,
            identifier=identifier,
            content=content if content is not None else {},
            correlation_id=correlation_id,
        ).build()


class RavenfallTemplates:
    """Predefined templates for Ravenfall messages."""
    
    @staticmethod
    def chat_message(
        message: str,
        correlation_id: Optional[Union[str, UUID]] = None,
        recipient: Dict[str, Any] = RecipientBuilder.system().build()
    ) -> str:
        """Create a chat message for Ravenfall.
        
        Args:
            recipient: Recipient information dictionary
            sender_name: Name of the message sender
            message: The chat message
            channel: Channel name (default: "global")
            correlation_id: Optional correlation ID
            
        Returns:
            Formatted message string
        """
        return RavenfallMessageBuilder(
            recipient=recipient,
            format_str=message,
            args=[],
            identifier="message",
            correlation_id=correlation_id
        ).build()
    


# Convenience instances
ravenbot = RavenBotTemplates()
ravenfall = RavenfallTemplates()
