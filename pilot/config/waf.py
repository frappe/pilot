import re
from dataclasses import dataclass, field

from pilot.exceptions import ConfigError

# Accepted WAF modes, in UI order.
WAF_MODES = ("Off", "DetectionOnly", "On")

# Custom-rule vocabulary shared by validation, rendering, API, and UI.
WAF_RULE_FIELDS = (
    "uri_path",
    "uri_full",
    "query",
    "method",
    "source_ip",
    "user_agent",
    "header",
    "host",
)
WAF_RULE_OPERATORS = ("is", "is_not", "contains", "not_contains", "starts_with", "matches")
WAF_RULE_ACTIONS = ("block", "log", "skip")
WAF_RULE_MATCH = ("all", "any")

_SIZE_UNITS = {"k": 1024, "m": 1024**2, "g": 1024**3}


def parse_nginx_size(value: str) -> int:
    """Parse nginx sizes like '50m', '1g', or raw byte counts."""
    text = str(value).strip().lower()
    if not text:
        raise ValueError("empty size")
    if text[-1] in _SIZE_UNITS:
        return int(text[:-1]) * _SIZE_UNITS[text[-1]]
    return int(text)


@dataclass
class WafCondition:
    """One predicate in a custom WAF rule."""

    field: str
    operator: str
    value: str
    header_name: str = ""


@dataclass
class WafRule:
    """A custom rule compiled to ModSecurity SecRule(s)."""

    name: str
    action: str = "block"
    match: str = "all"
    enabled: bool = True
    conditions: list[WafCondition] = field(default_factory=list)


@dataclass
class WafConfig:
    """ModSecurity/OWASP CRS settings applied to every nginx vhost."""

    waf_exempt_path_pattern = re.compile(r"^/[A-Za-z0-9._~%/-]*$")
    # A custom-rule condition value is interpolated into a quoted SecLang operator
    # argument. Regex metacharacters are allowed (the "matches" operator), but a
    # double quote, newline, NUL, or a last backslash that escapes the closing quote
    # would break out of the string. Header names must be plain HTTP tokens.
    waf_rule_value_forbidden = re.compile(r'["\n\r\x00]|\\\Z')
    # The rule name is wrapped in a single-quoted SecLang msg inside a double-quoted
    # action list, so it must contain neither quote style nor a newline.
    waf_rule_name_forbidden = re.compile(r"""["'\n\r\x00]|\\\Z""")
    # An exclusion tunes the rules. It does not load files or run programs.
    waf_exclusion_forbidden = re.compile(
        r"[\n\r\x00]|^\s*(include|secremoterules|secrulescript)|\bexec\s*:", re.IGNORECASE
    )
    waf_max_rules = 100
    waf_max_conditions = 10
    waf_max_value_len = 1024

    enabled: bool = False
    mode: str = "DetectionOnly"  # "DetectionOnly" | "On" | "Off"
    paranoia: int = 1
    inbound_threshold: int = 5
    body_limit: str = "50m"
    inspect_responses: bool = False
    exclusions: list[str] = field(default_factory=list)
    exempt_paths: list[str] = field(default_factory=list)
    custom_rules: list[WafRule] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict | None) -> "WafConfig":
        """The WAF config from its TOML table."""
        if not data:
            return cls()
        # Let validate() report non-integers as ConfigError.
        return cls(
            enabled=bool(data.get("enabled", False)),
            mode=str(data.get("mode", "DetectionOnly")),
            paranoia=data.get("paranoia", 1),
            inbound_threshold=data.get("inbound_threshold", 5),
            body_limit=str(data.get("body_limit", "50m")),
            inspect_responses=bool(data.get("inspect_responses", False)),
            exclusions=[str(line) for line in data.get("exclusions", [])],
            exempt_paths=[str(path) for path in data.get("exempt_paths", [])],
            custom_rules=[cls._parse_rule(rule) for rule in data.get("custom_rules", [])],
        )

    @staticmethod
    def _parse_rule(data: dict) -> WafRule:
        """A custom rule from its TOML table."""
        # Values pass through as strings; validate() is the authoritative check.
        return WafRule(
            name=str(data.get("name", "")),
            action=str(data.get("action", "block")),
            match=str(data.get("match", "all")),
            enabled=bool(data.get("enabled", True)),
            conditions=[
                WafCondition(
                    field=str(cond.get("field", "")),
                    operator=str(cond.get("operator", "")),
                    value=str(cond.get("value", "")),
                    header_name=str(cond.get("header_name", "")),
                )
                for cond in data.get("conditions", [])
            ],
        )

    def validate(self, nginx_max_body_size: str) -> None:
        """Raise when the WAF config is invalid."""
        if self.mode not in WAF_MODES:
            raise ConfigError(f"waf.mode '{self.mode}' is invalid. Must be one of: {', '.join(WAF_MODES)}.")
        if not isinstance(self.paranoia, int) or not 1 <= self.paranoia <= 4:
            raise ConfigError(
                f"waf.paranoia '{self.paranoia}' is invalid. Must be an integer between 1 and 4."
            )
        if not isinstance(self.inbound_threshold, int) or self.inbound_threshold < 1:
            raise ConfigError(
                f"waf.inbound_threshold '{self.inbound_threshold}' is invalid. Must be a positive integer."
            )
        try:
            body_limit = parse_nginx_size(self.body_limit)
        except ValueError as exc:
            raise ConfigError(
                f"waf.body_limit '{self.body_limit}' is not a valid size (e.g. '50m', '13107200')."
            ) from exc
        # Coupling only matters when the WAF is on: a body larger than what
        # ModSecurity buffers would be proxied to the app uninspected.
        if self.enabled and body_limit < parse_nginx_size(nginx_max_body_size):
            raise ConfigError(
                f"waf.body_limit '{self.body_limit}' must be >= nginx.client_max_body_size "
                f"'{nginx_max_body_size}', else large uploads bypass inspection."
            )
        for i, path in enumerate(self.exempt_paths):
            if len(path) > 255 or not self.waf_exempt_path_pattern.fullmatch(path):
                raise ConfigError(
                    f"waf.exempt_paths[{i}] '{path}' is invalid. Must be a URL path starting "
                    f"with '/' using only letters, digits, and . _ ~ % / - characters."
                )
        self._validate_exclusions()
        self._validate_custom_rules()

    def _validate_exclusions(self) -> None:
        """Raise when an exclusion does more than tune the rules."""
        for i, exclusion in enumerate(self.exclusions):
            if self.waf_exclusion_forbidden.search(exclusion):
                raise ConfigError(
                    f"waf.exclusions[{i}] is invalid. Must be one line that does not load files or run programs."
                )

    def _validate_custom_rules(self) -> None:
        """Raise when the custom rules are invalid."""
        if len(self.custom_rules) > self.waf_max_rules:
            raise ConfigError(f"waf.custom_rules has too many rules (max {self.waf_max_rules}).")
        for i, rule in enumerate(self.custom_rules):
            self._validate_custom_rule(f"waf.custom_rules[{i}]", rule)

    def _validate_custom_rule(self, prefix: str, rule: WafRule) -> None:
        """Raise when a custom rule is invalid."""
        if rule.action not in WAF_RULE_ACTIONS:
            raise ConfigError(
                f"{prefix}.action '{rule.action}' is invalid. Must be one of: {', '.join(WAF_RULE_ACTIONS)}."
            )
        if rule.match not in WAF_RULE_MATCH:
            raise ConfigError(
                f"{prefix}.match '{rule.match}' is invalid. Must be one of: {', '.join(WAF_RULE_MATCH)}."
            )
        if self.waf_rule_name_forbidden.search(rule.name) or len(rule.name) > 128:
            raise ConfigError(
                f"{prefix}.name is invalid. Must be under 128 chars with no quotes, newlines or trailing backslash."
            )
        self._validate_rule_conditions(prefix, rule.conditions)

    def _validate_rule_conditions(self, prefix: str, conditions: list[WafCondition]) -> None:
        """Raise when a rule's conditions are invalid."""
        if not conditions:
            raise ConfigError(f"{prefix} must have at least one condition.")
        if len(conditions) > self.waf_max_conditions:
            raise ConfigError(f"{prefix} has too many conditions (max {self.waf_max_conditions}).")
        for j, cond in enumerate(conditions):
            self._validate_condition(f"{prefix}.conditions[{j}]", cond)

    @staticmethod
    def _validate_condition(prefix: str, cond: WafCondition) -> None:
        """Raise when a condition is invalid."""
        if cond.field not in WAF_RULE_FIELDS:
            raise ConfigError(
                f"{prefix}.field '{cond.field}' is invalid. Must be one of: {', '.join(WAF_RULE_FIELDS)}."
            )
        if cond.operator not in WAF_RULE_OPERATORS:
            raise ConfigError(
                f"{prefix}.operator '{cond.operator}' is invalid. Must be one of: {', '.join(WAF_RULE_OPERATORS)}."
            )
        if not cond.value:
            raise ConfigError(f"{prefix}.value is required.")
        if len(cond.value) > WafConfig.waf_max_value_len or WafConfig.waf_rule_value_forbidden.search(
            cond.value
        ):
            raise ConfigError(
                f"{prefix}.value is invalid. Must be under {WafConfig.waf_max_value_len} chars with no double quotes, newlines or trailing backslash."
            )
        _validate_header_condition(prefix, cond)
        _validate_source_ip_condition(prefix, cond)


def _validate_header_condition(prefix: str, cond: WafCondition) -> None:
    """Raise when a header condition has an invalid header name."""
    if cond.field == "header" and not re.fullmatch(r"[A-Za-z0-9-]{1,64}", cond.header_name):
        raise ConfigError(
            f"{prefix}.header_name '{cond.header_name}' is invalid. Must be an HTTP header token (letters, digits, hyphen)."
        )


def _validate_source_ip_condition(prefix: str, cond: WafCondition) -> None:
    """Raise when a source IP condition has an invalid address."""
    if cond.field != "source_ip":
        return

    import ipaddress

    for entry in cond.value.split(","):
        try:
            ipaddress.ip_network(entry.strip(), strict=False)
        except ValueError as exc:
            raise ConfigError(f"{prefix}.value '{entry.strip()}' is not a valid IP or CIDR range.") from exc
