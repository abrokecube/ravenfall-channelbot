"""Small Prometheus helpers for the bot's own commands and monitors.

AI help has its own, guarded reader in `bot/ai_help/prometheus.py`.
"""

import time
from typing import List, TypedDict

from .clients.session import get_session
from .config import ConfigError, get_settings


class PrometheusMetric(TypedDict):
    __name__: str
    job: str
    instance: str


class PromethusInstantResult(TypedDict):
    metric: PrometheusMetric
    value: List[float | str]


def _base_url() -> str:
    """`PROMETHEUS_URL` without a trailing slash.

    Raises:
        ConfigError: `PROMETHEUS_URL` isn't set.
    """
    url = (get_settings().prometheus_url or "").strip().rstrip("/")
    if not url:
        raise ConfigError("PROMETHEUS_URL must be set")
    return url


async def get_prometheus_series(query: str, duration_s: float, step_s: int = 20, *, end: float | None = None):
    """The `result` of a range query over the `duration_s` seconds before `end` (now)."""
    url = _base_url()
    now = time.time() if end is None else end
    start = now - duration_s
    async with get_session().get(
        f"{url}/api/v1/query_range",
        params={"query": query, "start": str(start), "end": str(now), "step": str(step_s)},
    ) as r:
        result = await r.json()
    data = result['data']['result']
    return data


async def get_prometheus_instant(query: str) -> List[PromethusInstantResult] | None:
    """The `result` of an instant query."""
    url = _base_url()
    async with get_session().get(f"{url}/api/v1/query", params={"query": query}) as r:
        result = await r.json()
    data = result['data']['result']
    return data
