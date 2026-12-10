"""The `monitoring` source: a service on this machine serving a log cache and Telemetry at <url>/monitoring, in the shape OBP-API and the OBP apps serve them (GET /monitoring/log-cache/{level} and GET /monitoring/telemetry), with no sign-in. The Telemetry says which commit runs.

It is for a service that has no way to check a token, such as OBP-Bank-Node, which runs on a bank's own network far from any OBP-API or identity provider. Because nothing guards the endpoints, the service serves them on a loopback address only, and Senti reads them only from one: an instance reading this source must have a url on localhost (model.py checks).
"""

import ipaddress
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx

from . import LOGS, TELEMETRY, Source

if TYPE_CHECKING:
    from ..config import Config


def on_this_machine(url: str) -> bool:
    """Whether the url is on a loopback address: localhost, 127.x.x.x or ::1."""
    host = (urlsplit(url).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:  # a name other than localhost, which could be anywhere
        return False


class MonitoringSource(Source):
    name = "monitoring"
    offers = frozenset({LOGS, TELEMETRY})

    def __init__(self, config: "Config", http: httpx.Client | None = None):
        super().__init__(config)
        self.http = http or httpx.Client(timeout=30)

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = f"{self.config.obp_base_url}/monitoring/{path}"
        try:  # name the url, and say the service may be down when nothing answers
            response = self.http.get(url, params=params)
        except httpx.ConnectError as e:
            raise RuntimeError(f"GET {url} failed: {e}. Is the service running on this machine?") from e
        except httpx.HTTPError as e:
            raise RuntimeError(f"GET {url} failed: {e}") from e
        if response.status_code != 200:
            raise RuntimeError(f"GET {url} failed ({response.status_code}): {response.text[:300]}")
        return response.json()

    def logs(self, level: str, limit: int) -> list[str]:
        return [entry["message"] for entry in self._get(f"log-cache/{level}", {"limit": limit}).get("entries", [])]

    def telemetry(self) -> dict:
        return self._get("telemetry")
