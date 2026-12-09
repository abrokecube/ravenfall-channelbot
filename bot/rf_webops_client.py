import aiohttp
import asyncio
from typing import List, Dict, Any, Optional
from urllib.parse import quote

from .clients.session import get_session

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60*15)
# Chat lookups: webops answers from its cached catalogue, so a slow reply means it is down.
LOOKUP_TIMEOUT = aiohttp.ClientTimeout(total=10)

class WebOpsClient:
    def __init__(self, base_url: str = "http://127.0.0.1:7102"):
        self.base_url = base_url.rstrip("/")

    async def redeem_items(self, item_id: str, quantity: int, characters: List[Dict[str, str]]) -> Dict[str, Any]:
        """
        Redeem items for a list of characters.
        characters: List of dicts with 'username' and 'id'.
        """
        url = f"{self.base_url}/redeem"
        payload = {
            "item_id": item_id,
            "quantity": quantity,
            "characters": characters
        }
        async with get_session().post(url, json=payload, timeout=REQUEST_TIMEOUT) as response:
            if response.status != 200:
                text = await response.text()
                raise Exception(f"Redemption failed: {response.status} - {text}")
            return await response.json()

    async def get_total_loyalty_points(self, usernames: List[str]) -> Dict[str, Any]:
        """
        Get total loyalty points for a list of usernames.
        """
        url = f"{self.base_url}/loyalty/points"
        payload = {
            "usernames": usernames
        }
        async with get_session().post(url, json=payload, timeout=REQUEST_TIMEOUT) as response:
            if response.status != 200:
                text = await response.text()
                raise Exception(f"Failed to get points: {response.status} - {text}")
            return await response.json()

    async def get_shop_item(self, name: str) -> Optional[Dict[str, Any]]:
        """The vendor's row for an item (``name``, ``stock``, ``price``), or None when the vendor doesn't list it.

        ``price`` is what the vendor charges for one, right now.
        """
        url = f"{self.base_url}/shop/item/{quote(name, safe='')}"
        async with get_session().get(url, timeout=LOOKUP_TIMEOUT) as response:
            if response.status == 404:
                return None
            if response.status != 200:
                text = await response.text()
                raise Exception(f"Vendor lookup failed: {response.status} - {text}")
            data = await response.json()
            return data.get("item")
