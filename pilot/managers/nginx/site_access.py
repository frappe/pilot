from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING

from pilot.internal import request_guard

if TYPE_CHECKING:
    from pilot.config.site_access import AccessCondition, AccessRule, SiteAccess

# Characters that a regular expression can hold and an nginx quoted string cannot.
NGINX_ESCAPES = str.maketrans({"\\": "\\\\", '"': '\\"'})


class SiteAccessMap:
    """The nginx maps that decide who can open a request to one site.

    One map holds the rules in order, so the first match wins as in `request_guard.decide`. It reads
    `<unsafe><pattern results>:<method>:<path>`. Each regular expression of a rule has its own map,
    where it sees only the path, so no expression can change the meaning of another rule."""

    def __init__(self, site_name: str, access: SiteAccess) -> None:
        self.access = access
        digest = hashlib.sha256(site_name.encode()).hexdigest()[:16]
        self.variable = f"$pilot_site_access_{digest}"
        self.patterns: list[str] = []

    def render(self) -> str:
        """The maps of the site."""
        # Built first, because it collects the patterns.
        rules = [self._rule_line(rule) for rule in self.access.rules if rule.enabled]
        maps = [
            f"map $uri {self._pattern_variable(index)} {{\n    default 0;\n    {self._quote('~' + pattern)} 1;\n}}\n"
            for index, pattern in enumerate(self.patterns)
        ]
        results = "".join(f"${{{self._pattern_variable(index)[1:]}}}" for index in range(len(self.patterns)))
        lines = [
            f"    default {self._level(self.access.default)};",
            "    # A path that nginx and Frappe can read in two ways.",
            '    "~^1" refused;',
            "    # Certificates and the error pages of nginx are always open.",
            r'    "~^[^:]*:(?:GET|HEAD):/\\.well-known/acme-challenge/" public;',
            '    "~^[^:]*:[^:]*:/_errors/" public;',
            *rules,
        ]
        source = f"${{pilot_unsafe_path}}{results}:$request_method:$uri"
        maps.append(f'map "{source}" {self.variable} {{\n' + "\n".join(lines) + "\n}\n")
        return "\n".join(maps)

    def _rule_line(self, rule: AccessRule) -> str:
        """One map line: a lookahead for each condition."""
        checks = "".join(self._condition(condition, rule.access == "vpn") for condition in rule.conditions)
        return f"    {self._quote(f'~^{checks}')} {self._level(rule.access)};"

    def _condition(self, condition: AccessCondition, is_closing: bool) -> str:
        """The lookahead for a condition."""
        if condition.field == "method":
            methods = "(?:GET|HEAD)" if condition.value == "GET" else condition.value
            kind = "=" if condition.operator == "is" else "!"
            return f"(?{kind}[^:]*:{methods}:)"
        if condition.operator == "matches":
            self.patterns.append(condition.value)
            # Position 0 is the unsafe flag.
            return f"(?=.{{{len(self.patterns)}}}1)"
        if is_closing:
            return f"(?=[^:]*:[^:]*:{self._closed_page(condition)})"
        path = re.escape(condition.value.rstrip("/"))
        end = r"/*\z" if condition.operator == "is" else r"(?:/|\z)"
        return f"(?=[^:]*:[^:]*:{path}{end})"

    @staticmethod
    def _closed_page(condition: AccessCondition) -> str:
        """Every path of a closed page, as in `request_guard.page_of`."""
        has_version = request_guard.has_api_version(condition.value)
        value = condition.value if has_version else request_guard.without_api_version(condition.value)
        page = request_guard.page_of(value)
        path = re.escape(page)
        if not has_version:
            path = re.sub(r"^/api(?=/|$)", "/api(?:/v[0-9]+)?", path)
        if request_guard.is_api_method(page):
            return rf"(?i:{path}(?:/|\z))"
        end = r"(?:/|\.html|\.md|/index)*\z"
        if condition.operator == "is_or_under":
            end = f"(?:/|{end})"
        return f"(?i:{path}{end})"

    def _pattern_variable(self, index: int) -> str:
        """The variable with the result of a regular expression."""
        return f"{self.variable}_{index}"

    @staticmethod
    def _level(access: str) -> str:
        """The map value for an access level."""
        return "public" if access == "everyone" else "refused"

    @staticmethod
    def _quote(value: str) -> str:
        """The value as an nginx string."""
        return f'"{value.translate(NGINX_ESCAPES)}"'


class AdminAccessMap:
    """The nginx map for a Pilot that only the VPN opens. Central calls the API from outside with a bearer
    token, so those requests pass here and the Admin checks the token."""

    def __init__(self, bench_name: str) -> None:
        self.variable = "$pilot_admin_access_" + re.sub(r"[^a-zA-Z0-9_]", "_", bench_name)

    def render(self) -> str:
        """The map of the Admin."""
        return (
            f'map "${{pilot_unsafe_path}}:$uri:$http_authorization" {self.variable} {{\n'
            "    default refused;\n"
            '    "~^1" refused;\n'
            r'    "~^0:/\\.well-known/acme-challenge/" public;' + "\n"
            '    "~^0:/_errors/" public;\n'
            '    "~^0:/api/v1/health:" public;\n'
            '    "~^0:/api/v1/[^:]*:Bearer ." public;\n'
            "}\n"
        )
