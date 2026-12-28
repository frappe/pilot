from __future__ import annotations

import pytest

from pilot.internal.validators import is_git_revision, is_server_name, validate_repo_url


@pytest.mark.parametrize(
    ("revision", "is_valid"),
    [
        ("abc1234", True),
        ("v1.2.3", True),
        ("--upload-pack=x", False),
        ("a b", False),
        ("", False),
        (None, False),
    ],
)
def test_a_git_revision_is_one_word_and_no_option(revision: object, is_valid: bool) -> None:
    assert is_git_revision(revision) is is_valid


@pytest.mark.parametrize(
    ("name", "is_valid"),
    [
        ("erp.example.com", True),
        ("my_site.localhost", True),
        ("a.com; }", False),
        ("a.com\n", False),
        ("", False),
    ],
)
def test_a_server_name_is_one_plain_word(name: str, is_valid: bool) -> None:
    assert is_server_name(name) is is_valid


def test_repository_urls() -> None:
    assert validate_repo_url("git@github.com:frappe/frappe.git") is None
    assert validate_repo_url("https://github.com/frappe/frappe") is None
    assert validate_repo_url("git@-oOption=x:repo.git")
    assert validate_repo_url("https://github.com/a/b\n--option")
