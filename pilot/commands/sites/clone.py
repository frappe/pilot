import secrets
from dataclasses import dataclass
from typing import Annotated, ClassVar

from pilot.commands import Arg, Command
from pilot.exceptions import BenchError


@dataclass(kw_only=True)
class CloneSiteCommand(Command):
    name: ClassVar[str] = "clone-site"
    help: ClassVar[str] = "Copy a site's database and uploads into one or more fresh sites."

    source: Annotated[str, Arg(help="Source site name.")]
    targets: Annotated[list[str], Arg(help="New site name(s).", metavar="target")]
    target_bench: Annotated[str, Arg(help="Destination bench; defaults to the current bench.")] = ""
    admin_password: Annotated[
        str | None, Arg(help="New site's Administrator password; generated if omitted.")
    ] = None
    ephemeral: Annotated[
        bool,
        Arg(help="Skip routing/TLS/password reset and clone into one or more test sites in parallel."),
    ] = False
    tmpfs: Annotated[
        bool,
        Arg(help="Place cloned SQLite databases in /dev/shm tmpfs (requires --ephemeral)."),
    ] = False

    def run(self) -> None:
        """Clone the site."""
        from pilot.config import BenchConfig
        from pilot.core.bench import Bench

        if self.tmpfs and not self.ephemeral:
            raise BenchError("--tmpfs requires --ephemeral.")
        if self.ephemeral:
            if self.target_bench:
                raise BenchError("--ephemeral cloning only supports the current bench.")
            if self.admin_password is not None:
                raise BenchError("--admin-password cannot be used with --ephemeral.")
            self.bench.site(self.source).clone_ephemeral(
                self.targets, tmpfs=self.tmpfs, on_progress=self.report
            )
            return

        if len(self.targets) != 1:
            raise BenchError("Multiple target sites require --ephemeral.")
        if self.target_bench:
            BenchConfig.default(self.target_bench).validate()
        destination = Bench(self.bench.path.parent / self.target_bench) if self.target_bench else self.bench
        password = secrets.token_urlsafe(24) if self.admin_password is None else self.admin_password
        self.bench.site(self.source).clone(self.targets[0], destination, password, self.report)
        if self.admin_password is None:
            self.report(f"Generated Administrator password: {password}")
