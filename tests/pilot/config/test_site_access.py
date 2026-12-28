from __future__ import annotations

import pytest

from pilot.config.site_access import SiteAccess
from pilot.exceptions import ConfigError


def _rules(**change) -> dict:
    """A valid config with one rule, with some keys of the rule changed."""
    condition = {"field": "path", "operator": "is", "value": "/shop"}
    return {
        "default": "vpn",
        "rules": [{"name": "Shop", "access": "everyone", "conditions": [condition], **change}],
    }


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {},
        {"default": "vpn"},
        {"default": "private", "rules": []},
        _rules(access="nobody"),
        _rules(conditions=[]),
        _rules(name="two\nlines"),
        _rules(conditions=[{"field": "path", "operator": "is"}]),
        _rules(conditions=[{"field": "path", "operator": "is", "value": "shop"}]),
        _rules(conditions=[{"field": "path", "operator": "is", "value": "/a\n} evil"}]),
        _rules(conditions=[{"field": "path", "operator": "matches", "value": "^/feeds/["}]),
        _rules(conditions=[{"field": "method", "operator": "is", "value": "FETCH"}]),
        _rules(conditions=[{"field": "ip", "operator": "is", "value": "10.0.0.1"}]),
    ],
)
def test_malformed_rules_are_refused_and_close_the_site(data: object) -> None:
    with pytest.raises(ConfigError):
        SiteAccess.from_dict(data)

    assert SiteAccess.from_site_config({"vpn_access": data}) == SiteAccess(default="vpn", rules=[])


def test_site_without_rules_is_open() -> None:
    assert not SiteAccess.from_site_config({"db_name": "x"}).is_restricted


def test_rule_that_is_off_does_not_count() -> None:
    access = SiteAccess.from_dict(_rules(enabled=False))

    assert access.decide("GET", "/shop") == {"access": "vpn", "rule": None}
    assert not access.has_public_paths
