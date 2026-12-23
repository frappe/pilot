from __future__ import annotations

import http.client
import re
import subprocess
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote

from pilot.exceptions import BenchError, CommandError
from pilot.internal.command import run_command

if TYPE_CHECKING:
    from pilot.core.bench import Bench

LOG_LINE = re.compile(r'\] "(?P<method>\S+) (?P<path>[^"]*)" (?P<status>\d{3}) "(?P<host>[^"]*)"')
ASSET = re.compile(r'(?:src|href)="(/assets/[^"?#]+\.(?:js|css))')
NOT_PAGES = ("/api/", "/assets/", "/files/", "/private/", "/socket.io")
JOB = "import sys; from frappe.utils.background_jobs import execute_job; execute_job(sys.argv[1], 'frappe.ping', None, 'ping', {})"


class BrokenReleaseError(BenchError):
    """The new release starts but does not work."""


@dataclass
class Tally:
    """How many requests nginx answered, and how many of them the web process failed."""

    total: int = 0
    failed: int = 0

    @property
    def rate(self) -> float:
        """The share that failed."""
        return self.failed / self.total if self.total else 0.0


class ReleaseCheck:
    """Decides whether the new release works, against how the old one does.

    `check_jobs` and `check` run while nginx still sends users to the old release. `watch` follows the first
    real requests to the new one, and finds what only a signed-in user can."""

    poll_seconds = 2
    page_limit = 10
    log_tail_bytes = 5 * 1024 * 1024

    def __init__(self, bench: "Bench") -> None:
        self.bench = bench
        self.log_path = bench.logs_path / "nginx-access.log"

    @property
    def log_size(self) -> int:
        """Where the access log ends now."""
        return self.log_path.stat().st_size if self.log_path.exists() else 0

    def check(self, old_port: int, new_port: int) -> None:
        """Raise when a page fails on the new release, or a worker does not start."""
        lines = self.read_log(max(0, self.log_size - self.log_tail_bytes))
        for site in self.bench.sites():
            for path in self.get_pages(lines, site.config.name):
                self.check_page(site.config.name, path, old_port, new_port)
        self.check_workers()

    def get_pages(self, lines: Iterable[str], site: str) -> list[str]:
        """The start page, the login page and those the site's users open most."""
        opened: Counter[str] = Counter()
        for line in lines:
            request = LOG_LINE.search(line)
            if request and (request["host"], request["method"], request["status"]) == (site, "GET", "200"):
                opened[request["path"]] += 1
        pages = [path for path, _count in opened.most_common() if not path.startswith(NOT_PAGES)]
        return list(dict.fromkeys(("/", "/login", *pages[: self.page_limit])))

    def check_page(self, site: str, path: str, old_port: int, new_port: int) -> None:
        """Raise when the page fails, or names a script or stylesheet that was not built. A page that the old
        release fails too says nothing about the new one."""
        status, body = self.fetch(new_port, site, path)
        missing = self.get_missing_assets(body)
        if status and status < 500 and not missing:
            return
        old_status, old_body = self.fetch(old_port, site, path)
        if old_status >= 500 or (missing and missing <= self.get_missing_assets(old_body)):
            return
        reason = (
            f"needs {', '.join(sorted(missing))}, which is missing"
            if missing
            else f"answers {status or 'nothing'}"
        )
        raise BrokenReleaseError(f"The new release is broken: {path} on {site} {reason}.")

    def get_missing_assets(self, body: str) -> set[str]:
        """The scripts and stylesheets a page names that nginx cannot serve."""
        return {path for path in ASSET.findall(body) if not (self.bench.sites_path / path[1:]).exists()}

    @staticmethod
    def fetch(port: int, site: str, path: str) -> tuple[int, str]:
        """The status and body of a page for a guest, or status 0 without an answer."""
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        try:
            connection.request("GET", quote(path), headers={"X-Frappe-Site-Name": site, "Host": site})
            response = connection.getresponse()
            return response.status, response.read().decode(errors="replace")
        except (OSError, http.client.HTTPException):
            return 0, ""
        finally:
            connection.close()

    def check_jobs(self, env: dict[str, str]) -> None:
        """Raise when the new code fails a job that does nothing. It runs outside the queue, as a broken
        worker would first fail the jobs that wait there."""
        for site in self.bench.sites():
            name = site.config.name
            try:
                run_command([*self.bench.python_argv, "-c", JOB, name], cwd=self.bench.sites_path, env=env)
            except CommandError as error:
                raise BrokenReleaseError(
                    f"The new release is broken: jobs fail on {name}.\n{error}"
                ) from error

    def check_workers(self) -> None:
        """Raise when a worker unit does not stay up."""
        from pilot.managers.standby import Standby

        standby = Standby(self.bench)
        for unit in standby.main_worker_units:
            command = standby.manager._systemctl("is-active", "--quiet", unit)
            if subprocess.run(command, env=standby.manager._systemctl_env()).returncode != 0:
                raise BrokenReleaseError(f"The new release is broken: {unit} does not run.")

    def watch(self, switched_at: int, seconds: float) -> None:
        """Raise when requests logged after the offset `switched_at` fail that did not fail before it."""
        start = max(0, switched_at - self.log_tail_bytes)
        before = self.count(self.read_log(start, switched_at))
        deadline = time.monotonic() + seconds
        while True:
            if broken := self.find_broken(before, self.count(self.read_log(switched_at))):
                raise BrokenReleaseError(f"The new release is broken: {'; '.join(broken)}.")
            if time.monotonic() >= deadline:
                return
            time.sleep(self.poll_seconds)

    def read_log(self, start: int, end: int | None = None) -> list[str]:
        """The access log's lines between two offsets. A log that was rotated since is read from its start."""
        if not self.log_path.exists():
            return []
        with self.log_path.open("rb") as log:
            log.seek(start if start <= self.log_size else 0)
            data = log.read() if end is None else log.read(max(0, end - start))
        return data.decode(errors="replace").splitlines()

    @staticmethod
    def count(lines: Iterable[str]) -> dict[tuple[str, str], Tally]:
        """Tallies by site and endpoint, and for each whole site under an empty endpoint. 503 means busy or
        closed for maintenance, not broken."""
        tallies: dict[tuple[str, str], Tally] = {}
        for line in lines:
            if not (request := LOG_LINE.search(line)):
                continue
            # A segment with a digit in it is a name, such as a document's.
            path = re.sub(r"[^/]*\d[^/]*", "*", request["path"])
            is_failed = request["status"].startswith("5") and request["status"] != "503"
            for endpoint in ("", f"{request['method']} {path}"):
                tally = tallies.setdefault((request["host"], endpoint), Tally())
                tally.total += 1
                tally.failed += is_failed
        return tallies

    @staticmethod
    def find_broken(before: dict[tuple[str, str], Tally], after: dict[tuple[str, str], Tally]) -> list[str]:
        """What fails now and did not before: an endpoint that fails half its requests, or a site that fails
        a tenth of all. Fewer failures than these minimums can be chance."""
        broken = []
        for (site, endpoint), tally in after.items():
            minimum, rate = (5, 0.5) if endpoint else (10, 0.1)
            old_rate = before.get((site, endpoint), Tally()).rate
            if tally.failed >= minimum and tally.rate >= rate and tally.rate > 2 * old_rate:
                broken.append(f"{tally.failed} of {tally.total} requests failed: {site} {endpoint}".rstrip())
        return broken
