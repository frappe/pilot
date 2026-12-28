from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field

from pilot.exceptions import ConfigError
from pilot.internal import request_guard

ACCESS_FIELDS = {"path": ("is", "is_or_under", "matches"), "method": ("is", "is_not")}
ACCESS_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "QUERY")
ACCESS_LEVELS = ("everyone", "vpn")
SITE_ACCESS_KEY = "vpn_access"


@dataclass
class AccessCondition:
    """One check on the path or the HTTP method of a request."""

    field: str
    operator: str
    value: str


@dataclass
class AccessRule:
    """Who can open the requests that match every condition."""

    name: str
    access: str
    enabled: bool = True
    conditions: list[AccessCondition] = field(default_factory=list)


@dataclass
class SiteAccess:
    """Ordered VPN rules of a site. The first match wins, and `default` covers all other requests."""

    max_rules = 100
    max_conditions = 10
    max_value_length = 1024
    control_characters = re.compile(r"[\x00-\x1f\x7f]")

    default: str = "everyone"
    rules: list[AccessRule] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: object) -> SiteAccess:
        """The access rules from site_config.json or the API. Raises on anything malformed, because a
        rule that is dropped without a word can open a private page."""
        try:
            return cls._parse(data)
        except (AttributeError, KeyError, TypeError) as error:
            raise ConfigError("The VPN rules of the site are not valid.") from error

    @classmethod
    def _parse(cls, data) -> SiteAccess:
        """The access rules from a dict of the right shape."""
        access = cls(
            default=data["default"],
            rules=[
                AccessRule(
                    name=str(rule.get("name", "")).strip(),
                    access=rule["access"],
                    enabled=rule.get("enabled", True) is not False,
                    conditions=[
                        AccessCondition(entry["field"], entry["operator"], entry["value"])
                        for entry in rule["conditions"]
                    ],
                )
                for rule in data["rules"]
            ],
        )
        access.validate()
        return access

    @classmethod
    def from_site_config(cls, site_config: dict) -> SiteAccess:
        """The rules in site_config.json. Rules that cannot be read close the site: a private page must not open."""
        if SITE_ACCESS_KEY not in site_config:
            return cls()
        try:
            return cls.from_dict(site_config[SITE_ACCESS_KEY])
        except ConfigError as error:
            logging.error("Closed a site with unreadable VPN rules: %s", error)
            return cls.closed()

    @classmethod
    def closed(cls) -> SiteAccess:
        """Only the VPN, with no exceptions."""
        return cls(default="vpn")

    def to_dict(self) -> dict:
        """The rules as JSON."""
        return asdict(self)

    @property
    def is_restricted(self) -> bool:
        """Whether some request needs the VPN."""
        return self.default == "vpn" or any(rule.access == "vpn" for rule in self.rules if rule.enabled)

    @property
    def has_public_paths(self) -> bool:
        """Whether some request does not need the VPN."""
        return self.default == "everyone" or any(
            rule.access == "everyone" for rule in self.rules if rule.enabled
        )

    def decide(self, method: str, path: str) -> dict:
        """Who can open a request, and the index of the rule that decided it (None for the default)."""
        return request_guard.decide(self.to_dict(), method, path)

    def validate(self) -> None:
        """Raise when a rule is invalid."""
        if self.default not in ACCESS_LEVELS:
            raise ConfigError("Choose who can open all other requests.")
        if len(self.rules) > self.max_rules:
            raise ConfigError(f"A site can have at most {self.max_rules} VPN rules.")
        for index, rule in enumerate(self.rules, start=1):
            self._validate_rule(rule.name or f"Rule {index}", rule)

    def _validate_rule(self, label: str, rule: AccessRule) -> None:
        """Raise when a rule is invalid."""
        if rule.access not in ACCESS_LEVELS:
            raise ConfigError(f"{label}: choose who can open it.")
        if len(rule.name) > 128 or self.control_characters.search(rule.name):
            raise ConfigError(f"{label[:40]}: use a name of at most 128 characters on one line.")
        if not 1 <= len(rule.conditions) <= self.max_conditions:
            raise ConfigError(f"{label}: use 1 to {self.max_conditions} conditions.")
        for condition in rule.conditions:
            self._validate_condition(label, condition)

    def _validate_condition(self, label: str, condition: AccessCondition) -> None:
        """Raise when a condition is invalid."""
        if condition.operator not in ACCESS_FIELDS.get(condition.field, ()):
            raise ConfigError(f"{label}: this condition is not supported.")
        value = condition.value
        if not isinstance(value, str) or not value or len(value) > self.max_value_length:
            raise ConfigError(f"{label}: enter a value of at most {self.max_value_length} characters.")
        if self.control_characters.search(value):
            raise ConfigError(f"{label}: the value must be on one line.")
        if condition.field == "method":
            self._validate_method(label, value)
        elif condition.operator == "matches":
            self._validate_pattern(label, value)
        else:
            self._validate_path(label, value)

    @staticmethod
    def _validate_method(label: str, value: str) -> None:
        """Raise for an HTTP method that a rule cannot name."""
        if value not in ACCESS_METHODS:
            raise ConfigError(f"{label}: '{value}' is not a supported HTTP method.")

    @staticmethod
    def _validate_pattern(label: str, value: str) -> None:
        """Raise when a regular expression does not compile."""
        try:
            re.compile(value)
        except re.error as error:
            raise ConfigError(f"{label}: the regular expression is not valid: {error}.") from error

    @staticmethod
    def _validate_path(label: str, value: str) -> None:
        """Raise when a path cannot match the decoded path that nginx compares."""
        if not value.startswith("/"):
            raise ConfigError(f"{label}: the path must start with /.")
        if re.search(r"[?#]|%[0-9A-Fa-f]{2}", value):
            raise ConfigError(f"{label}: write the path without a query, # or % codes.")
        if "//" in value or re.search(r"/\.{1,2}(/|$)", value):
            raise ConfigError(f"{label}: write the path without //, . or .. parts.")
