"""The `code` source: a service whose code Senti reads, with no logs, Telemetry or metrics to read, such as a program that runs on a device Senti cannot reach. Senti reviews its code (the source scanner) and keeps the findings with its instance; the commit is the checkout's, so the page can say which commit was read. It needs no url and no sign-in.
"""

import subprocess
from typing import TYPE_CHECKING

from . import COMMIT, Source

if TYPE_CHECKING:
    from ..config import Config


class CodeSource(Source):
    name = "code"
    offers = frozenset({COMMIT})

    def __init__(self, config: "Config", http=None):
        super().__init__(config)

    def running_commit(self) -> str | None:
        """The commit checked out in the service's source, or None without a git checkout."""
        if not self.config.obp_api_source:
            return None
        try:
            out = subprocess.run(["git", "-C", self.config.obp_api_source, "rev-parse", "HEAD"],
                                 capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return out.stdout.strip() or None if out.returncode == 0 else None
