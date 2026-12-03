from dataclasses import dataclass, field
from typing import Annotated, ClassVar

from pilot.core.app import App
from pilot.core.site import Site
from pilot.integrations.marketplace import Marketplace
from pilot.tasks import Arg, Task, on_cancel, on_failure, on_success, step


@dataclass(kw_only=True)
class NewSiteTask(Task):
    command: ClassVar[str] = "new-site"

    name: str
    admin_password: Annotated[str, Arg(cli=False)]
    db_type: str | None = None
    apps: list[str] = field(default_factory=list)

    @property
    def resource_keys(self) -> list[str]:
        """Holds the new site and its hostname."""
        return [self.get_site_resource_key(self.name), self.get_host_resource_key(self.name)]

    def run(self) -> None:
        """Get missing apps and create the site."""
        self.require_production_privileges()
        self.bench.require_database_server(self.db_type)
        self.fetch_missing_apps()
        self.reload_for_site_apps()
        self.create()

    @step("reload", "Reload workers for the site's apps", icon="lucide-refresh-cw")
    def reload_for_site_apps(self) -> None:
        """Provisioning runs install-app, which enqueues jobs that import the
        site's apps. Always reload: an app already on the bench may still predate
        the running workers, having arrived through `pilot get-app`."""
        self.bench.reload_workers(raises=True)

    @on_failure
    @on_cancel
    def remove_failed_site(self) -> dict:
        """The callback args that remove the failed site."""
        return {"site": self.name}

    @on_success
    def release_site_creation(self) -> dict:
        """The callback args that release the site creation."""
        return {"site": self.name}

    @step("create", "Create site", icon="lucide-package-plus")
    def create(self) -> None:
        """Create the site."""
        Site.provision(
            self.bench,
            self.name,
            self.apps,
            self.admin_password,
            db_type=self.db_type,
            on_progress=self.report,
        )

    def fetch_missing_apps(self) -> None:
        """Fetch marketplace apps before Site.provision validates the app list."""
        installed = set(self.bench.registered_apps())
        missing = [name for name in self.apps if name not in installed]
        if not missing:
            return
        marketplace = Marketplace(self.bench)
        for app_name in missing:
            resolver = marketplace.find_app(app_name)
            with self.step("fetch", f"Fetch {app_name}"):
                App.from_repo(self.bench, resolver.repo, resolver.branch).install(
                    install_dependencies=True, commit=resolver.commit, on_progress=self.report
                )


if __name__ == "__main__":
    NewSiteTask.main()
