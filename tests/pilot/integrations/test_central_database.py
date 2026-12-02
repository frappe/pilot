from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from pilot.integrations.central.client import CentralClientError
from pilot.integrations.central.database import CentralDatabaseAssignment
from pilot.integrations.central.metadata import InstanceMetadata, MetadataUnavailableError

UNREADABLE = MetadataUnavailableError("The metadata service did not answer: timed out")
READY = {
    "status": "Ready",
    "host": "fdaa:1:2::3",
    "port": 3306,
    "agent_port": 7781,
    "agent_token": "token",
}


def _metadata(*database: str | Exception | None, credentials: list | None = None) -> MagicMock:
    """Each read of the database attribute takes the next answer, and the last one repeats."""
    answers = list(database)

    def read(name: str) -> dict | None:
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return json.loads(answer) if answer else None

    metadata = MagicMock(spec=InstanceMetadata)
    metadata.get_credentials.side_effect = credentials or [{"central_endpoint": "https://central"}]
    metadata.get_object_attribute.side_effect = read
    return metadata


def _assignment(database: str | None, *answers: dict, remote: bool = False, unassigned: bool = False):
    bench = MagicMock()
    bench.config.mariadb.remote = remote
    bench.config.mariadb.unassigned = unassigned
    client = MagicMock()
    client.get_database_access.side_effect = list(answers)
    assignment = CentralDatabaseAssignment(bench, _metadata(database), client)
    assignment.poll_seconds = 0
    return assignment, bench, client


def test_an_unassigned_host_waits_for_its_database_host_whatever_the_attribute_says() -> None:
    assignment, bench, client = _assignment(None, READY, unassigned=True)

    assert assignment.is_pending is True
    assert assignment.apply() is True

    assignment.metadata.get_object_attribute.assert_not_called()
    assert bench.setup_remote_database.call_args.kwargs["host"] == "fdaa:1:2::3"


def test_an_assigned_database_host_is_taken_over_with_the_agent_token_central_gives() -> None:
    assignment, bench, client = _assignment('{"remote": true}', {"status": "Pending"}, READY)

    assert assignment.apply() is True

    assert client.get_database_access.call_count == 2
    bench.setup_remote_database.assert_called_once()
    assert bench.setup_remote_database.call_args.kwargs | {"on_progress": None} == {
        "host": "fdaa:1:2::3",
        "agent_token": "token",
        "port": 3306,
        "agent_port": 7781,
        "on_progress": None,
    }


@pytest.mark.parametrize(
    ("database", "remote"),
    [
        pytest.param(None, False, id="no-attribute"),
        pytest.param('{"remote": false}', False, id="not-assigned"),
        pytest.param('{"remote": true}', True, id="already-remote"),
    ],
)
def test_a_vm_without_a_new_database_host_is_left_alone(database: str | None, remote: bool) -> None:
    assignment, bench, client = _assignment(database, READY, remote=remote)

    assert assignment.apply() is False

    client.get_database_access.assert_not_called()
    bench.setup_remote_database.assert_not_called()


@pytest.mark.parametrize(
    ("credentials", "database", "assigned"),
    [
        pytest.param([None, None, {}], ['{"remote": true}'], True, id="waits-for-the-credential"),
        pytest.param([{}], [UNREADABLE, UNREADABLE, '{"remote": true}'], True, id="waits-to-read-assigned"),
        pytest.param([{}], [UNREADABLE, None], False, id="waits-to-read-unset"),
    ],
)
def test_the_assignment_is_read_only_once_the_metadata_service_answers(
    credentials: list, database: list, assigned: bool, caplog
) -> None:
    assignment, _, _ = _assignment(None)
    assignment.metadata = _metadata(*database, credentials=credentials)

    with caplog.at_level("INFO"):
        assert assignment.is_assigned() is assigned

    assert assignment.metadata.get_credentials.call_count == len(credentials)
    assert assignment.metadata.get_object_attribute.call_count == len(database)
    assert len(caplog.records) == database.count(UNREADABLE)


@pytest.mark.parametrize(
    ("database", "remote", "pending"),
    [
        pytest.param('{"remote": true}', False, True, id="assigned-and-not-moved"),
        pytest.param('{"remote": true}', True, False, id="already-moved"),
        pytest.param('{"remote": false}', False, False, id="not-assigned"),
        pytest.param(None, False, False, id="no-attribute"),
    ],
)
def test_an_assignment_is_pending_until_the_host_moves(
    database: str | None, remote: bool, pending: bool
) -> None:
    assignment, _, _ = _assignment(database, remote=remote)

    assert assignment.is_pending is pending
    assignment.metadata.get_credentials.assert_not_called()


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"status": "Failed", "error": "The database host could not be created."}, "could not be created"),
        ({**READY, "agent_token": ""}, "missing: agent_token"),
        ({key: value for key, value in READY.items() if key != "agent_port"}, "missing: agent_port"),
    ],
)
def test_a_failed_or_incomplete_answer_stops_the_boot(answer: dict, message: str) -> None:
    assignment, bench, _ = _assignment('{"remote": true}', answer)

    with pytest.raises(CentralClientError, match=message):
        assignment.apply()
    bench.setup_remote_database.assert_not_called()
