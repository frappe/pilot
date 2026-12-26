from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from admin.backend.internal.session import Session
    from pilot.core.site import Site

logger = logging.getLogger("pilot.tokens")


class PilotTokenRenewal:
    """Replaces the Pilot token of each site on a bench before it expires."""

    check_seconds = 60.0

    def __init__(self, bench_root: Path) -> None:
        self.bench_root = bench_root

    def start(self, stop: threading.Event) -> None:
        """Renew on a background thread until stop is set."""
        threading.Thread(target=self.run, args=(stop,), name="pilot-token-renewal", daemon=True).start()

    def run(self, stop: threading.Event) -> None:
        """Renew now and then once per interval. A failed check is logged and the next one runs."""
        while not stop.is_set():
            try:
                self.renew_due()
            except Exception:
                logger.exception("Could not check the Pilot tokens of %s", self.bench_root)
            stop.wait(self.check_seconds)

    def renew_due(self) -> None:
        """Renew each site's token that is due. One broken site does not stop the others."""
        from admin.backend.internal.session import Session
        from pilot.core.bench import Bench

        bench = Bench(self.bench_root)
        session = Session(bench)
        # bench.sites() parses every config first, so one malformed config would fail them all.
        for config_path in sorted(bench.sites_path.glob("*/site_config.json")):
            name = config_path.parent.name
            # A rename leaves a link under the old name for a while.
            if config_path.parent.is_symlink():
                continue
            try:
                self.renew(bench.site(name), session)
            except Exception:
                logger.exception("Could not renew the Pilot token of %s", name)

    @staticmethod
    def renew(site: Site, session: Session) -> None:
        """Replace the site's token when it is due. A site without a token stays without one."""
        name = site.config.name
        token = site.config_file.read().get("pilot_auth_token")
        if not token or not session.is_pilot_token_due(token, name):
            return
        with site.config_file.updating() as config:
            token = config.get("pilot_auth_token")
            if token and session.is_pilot_token_due(token, name):
                config["pilot_auth_token"] = session.issue_pilot_token(name, replaces=token)
