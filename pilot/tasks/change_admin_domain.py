from dataclasses import dataclass
from typing import ClassVar

from pilot.tasks import Task, step


@dataclass(kw_only=True)
class ChangeAdminDomainTask(Task):
    """Move the admin to a new hostname, reissuing TLS and nginx behind it."""

    command: ClassVar[str] = "change-admin-domain"
    # Do not leave a partially switched route cancellable.
    is_cancellable_while_running: ClassVar[bool] = False

    domain: str
    tls: bool | None = None

    @property
    def resource_keys(self) -> list[str]:
        """Holds both hostnames until the old provider route is released."""
        current = self.bench.config.admin.domain
        hosts = [self.domain, *([current] if current else [])]
        return ["admin-domain", *(self.get_host_resource_key(host) for host in hosts)]

    def run(self) -> None:
        """Move the Admin to a new domain."""
        self.require_production_privileges()
        self.change_domain()

    @step("domain", lambda self: f"Move the admin to {self.domain}")
    def change_domain(self) -> None:
        """Change the admin domain, again while the domain provider gives no answer."""
        from pilot.core.adapters.provider_retry import ProviderRetry

        ProviderRetry(self.bench, self.report).run(
            lambda: self.bench.change_admin_domain(self.domain, self.tls, on_progress=self.report)
        )


if __name__ == "__main__":
    ChangeAdminDomainTask.main()
