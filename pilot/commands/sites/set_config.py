from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Annotated, ClassVar

from pilot.commands import Arg, Command
from pilot.exceptions import BenchError

PYTHON_LITERALS = {"True": "true", "False": "false", "None": "null"}
JSON_OPENERS = ("{", "[", '"')


def parse_config_value(key: str, raw: str) -> object:
    """Parse one CLI assignment value as strict JSON, falling back to plain string.
    A value that opens like a JSON object, array or string must parse."""
    if not raw:
        raise BenchError(f"Empty config value for '{key}'.")
    stripped = raw.strip()
    if stripped in PYTHON_LITERALS:
        hint = PYTHON_LITERALS[stripped]
        raise BenchError(f"Use JSON '{hint}' instead of Python '{stripped}' for '{key}'.")

    def reject_constant(token: str) -> object:
        raise BenchError(f"Invalid JSON value '{token}' for '{key}'.")

    try:
        value = json.loads(raw, parse_constant=reject_constant)
    except json.JSONDecodeError as error:
        if stripped.startswith(JSON_OPENERS):
            raise BenchError(f"Invalid JSON for '{key}': {error.msg} at column {error.colno}.") from error
        return raw
    if isinstance(value, float) and not math.isfinite(value):
        raise BenchError(f"Non-finite number '{raw}' is not valid JSON for '{key}'.")
    return value


def parse_config_assignments(entries: list[str]) -> dict:
    """Parse `key=value` CLI assignments into a validated JSON-typed dict."""
    from pilot.core.site.config.file import SiteConfigFile

    values: dict = {}
    for entry in entries:
        if "=" not in entry:
            raise BenchError(f"Expected key=value assignment, got '{entry}'.")
        key, raw = entry.split("=", 1)
        key = key.strip()
        if not key:
            raise BenchError(f"Empty config key in assignment '{entry}'.")
        if key in values:
            raise BenchError(f"Duplicate config key '{key}'.")
        values[key] = parse_config_value(key, raw)
    SiteConfigFile.validate_user_keys(values)
    return values


@dataclass(kw_only=True)
class SetSiteConfigCommand(Command):
    name: ClassVar[str] = "set-site-config"
    help: ClassVar[str] = "Set one or more site_config.json values directly (shallow replace per key)."

    site_name: Annotated[str, Arg(help="Site name.", metavar="site")]
    assignments: Annotated[
        list[str],
        Arg(
            help="Config entries as key=value (JSON booleans, numbers, objects, or plain strings).",
            metavar="key=value",
        ),
    ]

    def run(self) -> None:
        """Write the requested keys to site_config.json."""
        site = self.bench.site(self.site_name)
        if not site.exists:
            raise BenchError(f"Site '{self.site_name}' does not exist.")
        values = parse_config_assignments(self.assignments)
        site.config_file.set_values(values)
        self.report(f"Updated {', '.join(values)} in {self.site_name}/site_config.json.")
