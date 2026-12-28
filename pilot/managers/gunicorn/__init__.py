from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from pilot.internal import request_guard
from pilot.internal.template import Template

if TYPE_CHECKING:
    from pilot.core.bench import Bench


class GunicornManager:
    request_guard_source = Path(request_guard.__file__)
    config_template = Template.from_path(Path(__file__).parent / "templates" / "gunicorn.conf.py.template")

    def __init__(self, bench: "Bench") -> None:
        self.bench = bench

    @property
    def config_path(self) -> Path:
        """The gunicorn config file."""
        return self.bench.config_path / "gunicorn.conf.py"

    @property
<<<<<<< HEAD
    def admin_config_path(self) -> Path:
        """The Admin gunicorn config file."""
        return self.bench.config_path / "admin-gunicorn.conf.py"
=======
    def request_guard_path(self) -> Path:
        """The copy of the VPN check that the web process loads. A sandboxed one cannot read Pilot itself."""
        return self.bench.config_path / "request_guard.py"
>>>>>>> 6f581f3 (feat(vpn): Open sites, paths and Pilot only on the VPN (#1142))

    def generate_config(self) -> None:
        """Write the gunicorn config."""
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(self._render_config())
        self.request_guard_path.write_text(self.request_guard_source.read_text())

    def generate_admin_config(self) -> None:
        """Write admin Gunicorn config for socket activation."""
        cfg = self.bench.config.admin
        self.admin_config_path.parent.mkdir(parents=True, exist_ok=True)
        self.admin_config_path.write_text(
            f'bind = "127.0.0.1:{cfg.internal_port}"\n'
            f"workers = 1\n"
            f"threads = 4\n"
            f'worker_class = "gthread"\n'
            f"timeout = 120\n"
            # Requests in flight during a restart get this long. Event streams end at once:
            # admin.backend.draining closes them when the stop begins.
            f"graceful_timeout = 30\n"
            f"preload_app = False\n"
            # gunicorn 26 opens a control socket at one fixed path per user, which every
            # bench's master would share. Pilot does not use it; older gunicorn ignores this.
            f"control_socket_disable = True\n"
        )

    def _render_config(self) -> str:
        """The gunicorn config text."""
        cfg = self.bench.config.gunicorn
        worker_class = cfg.worker_class
        # gthread is required for threads to actually be used.
        if cfg.threads > 0 and worker_class == "sync":
            worker_class = "gthread"
        return self.config_template.render(
            bind=self._bind(),
            workers=cfg.worker_count,
            threads=cfg.threads,
            worker_class=worker_class,
            timeout=cfg.timeout,
            max_requests=cfg.max_requests,
            max_requests_jitter=cfg.max_requests_jitter,
        )

    def _bind(self) -> str:
        """The address gunicorn binds to."""
        return f"127.0.0.1:{self.bench.config.http_port}"

    @property
    def upstream_server(self) -> str:
        """The address nginx proxies to."""
        return self._bind()
