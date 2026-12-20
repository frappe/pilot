from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from pilot.core.site.login import origin

if TYPE_CHECKING:
    from pilot.core.bench import Bench


class BenchProduction:
    def __init__(self, bench: "Bench") -> None:
        self.bench = bench

    def restart_processes(self) -> None:
        """Restart the production processes, if production is on."""
        if not self.bench.config.production.enabled:
            return

        from pilot.managers.processes.base import ManagedProcessManager
        from pilot.managers.processes.local import ProcessManager

        manager = cast("ManagedProcessManager", ProcessManager.for_bench(self.bench))
        if not manager.is_configured():
            return
        manager.write_config()
        manager.reload_manager_config()
        manager.restart()

    def rebuild_process_set(self, on_progress: Callable[[str], None]) -> None:
        """Apply a changed process set, as when lite mode is switched. Unlike a
        restart this rewrites the bench configuration and reinstalls the units, so
        the ones lite mode drops are stopped and unlinked instead of lingering."""
        if not self.bench.config.production.enabled:
            return

        from pilot.core.bench.settings import BenchSettings
        from pilot.managers.processes.base import ManagedProcessManager
        from pilot.managers.processes.local import ProcessManager

        manager = cast("ManagedProcessManager", ProcessManager.for_bench(self.bench))
        # The configuration must build before the bench stops.
        manager.check_config()
        on_progress("Stopping the running processes")
        manager.stop()
        # A failed step must not leave the sites down.
        try:
            on_progress("Rewriting the bench configuration")
            self.bench.write_common_site_config()
            BenchSettings(self.bench).regenerate_nginx()
            on_progress("Installing the new process set")
            manager.write_config()
            manager.install_config()
            manager.reload_manager_config()
        finally:
            on_progress("Starting the new process set")
            manager.start_workload()

    def remove_production(self, on_progress: Callable[[str], None]) -> None:
        """Remove the process units, nginx config and admin domain, and turn production off."""
        production = self.bench.config.production
        if not production.enabled:
            on_progress(f"Bench {self.bench.config.name} is not deployed to production. Nothing to remove.")
            return

        self._remove_process_manager(production.process_manager)
        self._remove_nginx(on_progress)
        self._persist_production_disabled()
        self._report_removed_production(on_progress)

    def drop(self, on_progress: Callable[[str], None]) -> None:
        """Remove production, then delete the bench directory; it must have no sites."""
        import shutil

        name = self.bench.config.name
        self.bench.ensure_no_sites()
        if not self.bench.config.production.enabled:
            self._ensure_dev_bench_stopped()
            self._remove_setup_wizard_admin()
        self.remove_production(on_progress)
        self._release_admin_domain()

        from pilot.managers.platform import LegacyBindMount

        LegacyBindMount(self.bench.path).remove()
        on_progress(f"Deleting {self.bench.path}...")
        shutil.rmtree(self.bench.path, ignore_errors=True)
        on_progress(f"\nBench '{name}' dropped.")

    def _ensure_dev_bench_stopped(self) -> None:
        """A running `pilot start` (or setup wizard) would outlive its deleted bench."""
        from pilot.exceptions import BenchError
        from pilot.managers.processes.local import ProcessManager

        manager = ProcessManager(self.bench)
        if manager.is_running() or manager.is_admin_running():
            name = self.bench.config.name
            raise BenchError(f"Bench '{name}' is running. Stop it with 'pilot -b {name} stop', then retry.")

    def check_pgbouncer(self) -> None:
        """Fail before setup stops anything when PgBouncer is on but cannot run here."""
        from pilot.managers.database import PgBouncerManager

        if self.bench.config.db_type == "postgres" and self.bench.config.postgres.pgbouncer:
            PgBouncerManager(self.bench.config.postgres).check_can_run()

    def setup_pgbouncer(self) -> list[str]:
        """Start PgBouncer when `postgres.pgbouncer` is on, then point the sites at it or back at the server.
        PgBouncer serves the whole host, so the sites of every PostgreSQL bench move with it. Turned off,
        it is removed once the sites have moved. Return the sites whose login PgBouncer refused."""
        if self.bench.config.db_type != "postgres":
            return []
        from pilot.core.bench.config_files import BenchConfigFiles
        from pilot.managers.database import PgBouncerManager

        manager = PgBouncerManager(self.bench.config.postgres)
        if not self.bench.config.postgres.pgbouncer and not manager.is_provisioned():
            return []
        benches = self.postgres_benches
        if self.bench.config.postgres.pgbouncer:
            manager.provision(self.get_pgbouncer_pool_size(benches))
        ports = manager.ports
        refused = [
            name for bench in benches for name in BenchConfigFiles(bench).set_postgres_site_addresses(ports)
        ]
        manager.forget_previous_ports()
        if not self.bench.config.postgres.pgbouncer:
            self.remove_pgbouncer(benches)
        return refused

    def remove_pgbouncer(self, benches: list["Bench"]) -> None:
        """Make the web units require PostgreSQL again, so stopping PgBouncer does not stop them, then remove it."""
        from pilot.managers.database import PgBouncerManager
        from pilot.managers.processes.systemd import SystemdProcessManager

        for bench in benches:
            production = bench.config.production
            if not production.enabled or production.process_manager != "systemd":
                continue
            manager = SystemdProcessManager(bench)
            if manager.is_configured():
                manager.write_config()
                manager.reload_manager_config()
        PgBouncerManager(self.bench.config.postgres).deprovision()

    def resize_pgbouncer_pools(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Share PostgreSQL's connections again after a site is added or dropped. A failure keeps the old
        pool size, so it does not fail, and roll back, the site task."""
        if self.bench.config.db_type != "postgres":
            return
        from pilot.exceptions import BenchError
        from pilot.managers.database import PgBouncerManager

        manager = PgBouncerManager(self.bench.config.postgres)
        if not manager.is_enabled:
            return
        if manager.has_port_change:
            on_progress("PgBouncer keeps its pools until 'pilot setup production' moves it to its new port.")
            return
        try:
            manager.provision(self.get_pgbouncer_pool_size(self.postgres_benches))
        except BenchError as error:
            on_progress(
                f"Could not resize the PgBouncer pools ({error}). Run 'pilot setup production' to retry."
            )

    def get_pgbouncer_pool_size(self, benches: list["Bench"]) -> int:
        """Each site's pool size, from the sites of every PostgreSQL bench PgBouncer serves."""
        from pilot.managers.database import PgBouncerManager

        site_count = sum(len(bench.sites()) for bench in benches)
        return PgBouncerManager(self.bench.config.postgres).get_pool_size(site_count)

    @property
    def postgres_benches(self) -> list["Bench"]:
        """This bench and every other PostgreSQL bench on the host."""
        from pilot.core.bench import Bench
        from pilot.core.server import Server

        others = [Bench(path) for path in Server().bench_paths if path.resolve() != self.bench.path.resolve()]
        return [self.bench, *(bench for bench in others if bench.config.db_type == "postgres")]

    def _remove_setup_wizard_admin(self) -> None:
        """A bench in the setup wizard of a production host runs its Admin under the process manager.
        That Admin is a Pilot daemon, which would outlive its deleted bench."""
        process_manager = self.bench.config.production.process_manager
        if process_manager:
            self._remove_process_manager(process_manager)

    def setup_nginx(self, on_progress: Callable[[str], None]) -> None:
        """Write, install and reload the nginx config."""
        from pilot.exceptions import ConfigError
        from pilot.managers.nginx import NginxManager

        if not self.bench.config.production.enabled:
            raise ConfigError(
                "production.enabled must be true in bench.toml to run setup nginx. "
                "Production always uses nginx."
            )
        nginx_manager = NginxManager(self.bench)
        nginx_manager.install()
        self._install_waf()
        (self.bench.config_path / "nginx").mkdir(parents=True, exist_ok=True)
        nginx_manager.publish_config(ssl_ready=True)
        nginx_manager.setup_sudoers()
        nginx_manager.enable_at_boot()
        self._report_site_urls(nginx_manager, on_progress)

    def setup_letsencrypt(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Issue the certificates and install the renewal timer."""
        from pilot.exceptions import ConfigError
        from pilot.managers.letsencrypt import (
            LetsEncryptManager,
            install_renewal_timer,
            letsencrypt_email_required,
        )
        from pilot.managers.nginx import NginxManager

        if not letsencrypt_email_required(self.bench):
            on_progress(
                "No certificates to obtain: no site has a public domain and admin TLS is off. "
                "To enable TLS, run 'pilot setup production --admin-domain <domain> --tls "
                "--letsencrypt-email <email>'."
            )
            return
        if not self.bench.config.letsencrypt.email:
            raise ConfigError(
                "letsencrypt.email is not set. Run 'pilot setup production --letsencrypt-email <email>', or set letsencrypt.email in common_config.toml."
            )
        letsencrypt_manager = LetsEncryptManager(self.bench)
        nginx_manager = NginxManager(self.bench)
        letsencrypt_manager.install()
        letsencrypt_manager.setup_sudoers()
        install_renewal_timer()
        letsencrypt_manager.ensure_webroot()
        nginx_manager.apply_config()
        letsencrypt_manager.obtain_all()
        nginx_manager.apply_config()

    def setup_production(
        self,
        process_manager: str | None,
        admin_domain: str | None,
        admin_tls: bool | None,
        letsencrypt_email: str | None,
        best_effort_tls: bool,
        on_progress: Callable[[str], None],
    ) -> None:
        """Run the production setup."""
        from pilot.core.bench.setup import ProductionSetup

        ProductionSetup(
            self.bench,
            process_manager=process_manager,
            admin_domain=admin_domain,
            admin_tls=admin_tls,
            letsencrypt_email=letsencrypt_email,
            best_effort_tls=best_effort_tls,
        ).run(on_progress)

    def _remove_process_manager(self, process_manager: str) -> None:
        """Remove the systemd units or the supervisor config."""
        if process_manager == "systemd":
            from pilot.managers.processes.systemd import SystemdProcessManager

            SystemdProcessManager(self.bench).remove_units()
        else:
            from pilot.managers.processes.supervisor import SupervisorProcessManager

            SupervisorProcessManager(self.bench).shutdown()

    def _remove_nginx(self, on_progress: Callable[[str], None]) -> None:
        """Remove the nginx config; report a failure without raising."""
        from pilot.managers.nginx import NginxManager

        try:
            NginxManager(self.bench).uninstall_config()
        except Exception as exc:
            on_progress(f"  (nginx cleanup skipped: {exc})")

    def _persist_production_disabled(self) -> None:
        """Save production as disabled in bench.toml."""
        from pilot.config import BenchConfig

        with BenchConfig.open(self.bench.path, mode="raw") as data:
            production = data.setdefault("production", {})
            production["enabled"] = False
            production.pop("process_manager", None)
            production.pop("nginx", None)

    def _report_removed_production(self, on_progress: Callable[[str], None]) -> None:
        """Mark production off in memory and report it."""
        name = self.bench.config.name
        self.bench.config.production.enabled = False
        self.bench.config.production.process_manager = ""
        on_progress(f"\nProduction deployment removed for {name}.")
        on_progress("\nRun it locally with:")
        on_progress(f"  pilot -b {name} start")
        on_progress("\nDevelopment admin:")
        on_progress(f"  {self.bench.config.admin_url}")

    def _release_admin_domain(self) -> None:
        """Release the admin domain route."""
        from pilot.core.adapters.domain_provider import DomainRouteProvider

        domain = self.bench.config.admin.domain
        if domain:
            DomainRouteProvider(self.bench).release(domain)

    def _install_waf(self) -> None:
        """Install the WAF on Linux."""
        from pilot.managers.platform import HostPlatform

        if not HostPlatform().is_linux:
            return
        import sys

        from pilot.managers.waf import WafManager

        try:
            WafManager(self.bench).install()
        except Exception as exc:
            print(
                f"Warning: could not install the WAF (ModSecurity/CRS): {str(exc).rstrip('.')}. "
                f"Sites are unaffected; re-run setup to retry.",
                file=sys.stderr,
            )

    def _report_site_urls(self, nginx_manager, on_progress: Callable[[str], None]) -> None:
        """Report each site's URL, with https when it has a certificate."""
        tls = self.bench.config.admin.tls
        for site in self.bench.sites():
            if tls and site.config.ssl and nginx_manager.has_cert(site.config):
                on_progress(f"  https://{site.config.name}")
            else:
                on_progress(f"  {origin('http', site.config.name, self.bench.config.nginx.http_port)}")
        domain = self.bench.config.admin.domain
        if domain:
            scheme = "https" if tls and nginx_manager.has_admin_cert else "http"
            on_progress(f"  {scheme}://{domain} (admin)")
