from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from pilot.commands import Command


@dataclass(kw_only=True)
class AllowPublicAccess(Command):
    """Open Pilot without the VPN, for a person who can no longer connect to it."""

    name: ClassVar[str] = "allow-public-access"
    group: ClassVar[str] = "admin"
    help: ClassVar[str] = "Open Pilot without the VPN, when you can no longer connect to it."

    def run(self) -> None:
        """Turn off the VPN rule of the Admin."""
        if not self.bench.config.admin.is_vpn_only:
            self.report("Pilot is already open without the VPN.")
            return
        self.bench.admin_vpn.set_vpn_only(False)
        self.report("Pilot is open without the VPN again.")
