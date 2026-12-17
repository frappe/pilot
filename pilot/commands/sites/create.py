from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, ClassVar

from pilot.commands import Arg, Command
from pilot.exceptions import BenchError

if TYPE_CHECKING:
    from pilot.core.site import Site


@dataclass(kw_only=True)
class NewSiteCommand(Command):
    name: ClassVar[str] = "new-site"
    help: ClassVar[str] = "Create a new site and add it to bench.toml."

    site_name: Annotated[str, Arg(help="Site name (e.g. site2.localhost).", metavar="name")]
    admin_password: Annotated[str, Arg(help="Frappe admin password.")] = "admin"
    apps: Annotated[list[str] | None, Arg(help="Apps to assign (defaults to framework app).")] = None
    skip_assets: Annotated[bool, Arg(help="Skip building missing app assets.")] = False
    disable_scheduler: Annotated[
        bool,
        Arg(help="Skip enabling the scheduler and set pause_scheduler=1 (for ephemeral/CI sites)."),
    ] = False
    set_config: Annotated[
        list[str] | None,
        Arg(
            help="Set a site_config.json entry as key=value (repeatable; nested objects replace existing keys).",
            metavar="key=value",
            action="append",
        ),
    ] = None
    db_type: Annotated[str | None, Arg(cli=False)] = None

    def __post_init__(self) -> None:
        if not isinstance(self.admin_password, str) or not self.admin_password.strip():
            raise BenchError("Site Administrator password must not be empty.")
        if not self.apps:
            framework = self.bench.config.framework_app.name
            self.apps = [framework] if framework else []
        self.site: "Site | None" = None

    def run(self) -> None:
        """Create the site."""
        from pilot.commands.sites.set_config import parse_config_assignments
        from pilot.core.site import Site

        site_config = parse_config_assignments(self.set_config) if self.set_config else None
        self.site = Site.provision(
            self.bench,
            self.site_name,
            self.apps,
            self.admin_password,
            db_type=self.db_type,
            skip_assets=self.skip_assets,
            disable_scheduler=self.disable_scheduler,
            site_config=site_config,
            on_progress=self.report,
        )
