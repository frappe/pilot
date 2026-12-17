from __future__ import annotations

import socket
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from pilot.exceptions import DomainProviderUnavailableError

if TYPE_CHECKING:
    from pilot.core.bench import Bench

INTERNET_ADDRESSES = ("1.1.1.1", "8.8.8.8")
INTERNET_WAIT_SECONDS = 60
RETRY_WINDOW_SECONDS = 120
RETRY_DELAY_SECONDS = 5


class ProviderRetry:
    """Runs a route change on a Central-managed host until the domain provider answers.

    A new server can start this work before its network and DNS are ready."""

    def __init__(self, bench: "Bench", on_progress: Callable[[str], None]) -> None:
        self.bench = bench
        self.on_progress = on_progress

    def run(self, change: Callable[[], None]) -> None:
        """Run the change, and run it again while the provider gives no answer."""
        if not self.bench.config.central.enabled:
            change()
            return

        deadline = time.monotonic() + RETRY_WINDOW_SECONDS
        self.wait_for_internet()
        while True:
            try:
                change()
                return
            except DomainProviderUnavailableError as error:
                if time.monotonic() + RETRY_DELAY_SECONDS > deadline:
                    raise
                self.on_progress(f"{error}\nTrying again in {RETRY_DELAY_SECONDS} seconds...")
            time.sleep(RETRY_DELAY_SECONDS)

    def wait_for_internet(self) -> None:
        """Wait until the host reaches the internet. Stops after a minute without an error, because
        a firewall can block these addresses and still let the host reach Central."""
        deadline = time.monotonic() + INTERNET_WAIT_SECONDS
        if self.is_internet_reachable():
            return

        self.on_progress("Waiting for the internet connection...")
        while time.monotonic() < deadline:
            time.sleep(1)
            if self.is_internet_reachable():
                return
        self.on_progress("The internet test got no answer. Continuing without it.")

    def is_internet_reachable(self) -> bool:
        """Whether one of the public addresses accepts a connection. Uses no DNS."""
        for address in INTERNET_ADDRESSES:
            try:
                socket.create_connection((address, 443), timeout=2).close()
                return True
            except OSError:
                continue
        return False
