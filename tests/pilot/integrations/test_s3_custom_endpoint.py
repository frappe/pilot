from unittest.mock import Mock

import pytest
from quart import Quart

from admin.backend.api.v1.settings import ConfigPatcher, s3_provider_options, settings_bp
from admin.backend.middleware import install_body_reader
from pilot.config import S3Config
from pilot.config.bench import BenchConfig
from pilot.core.bench.settings.payload import SettingsPayload
from pilot.integrations.central import CentralClient, CentralClientError
from pilot.integrations.s3 import base
from pilot.internal.toml import Toml


def bench_config() -> BenchConfig:
    return BenchConfig._from_dict(
        {
            "bench": {"name": "test-bench", "python": "3.14"},
            "apps": [
                {
                    "name": "frappe",
                    "repo": "https://github.com/frappe/frappe",
                    "branch": "develop",
                }
            ],
            "mariadb": {"root_password": "root"},
            "admin": {"domain": "admin.example.com"},
        }
    )


def test_custom_endpoint_overrides_provider_endpoint(monkeypatch) -> None:
    boto3 = Mock()
    monkeypatch.setattr(base, "load_boto3", lambda: None)
    monkeypatch.setattr(base, "boto3", boto3)
    monkeypatch.setattr(base, "Config", Mock(return_value="client-config"))

    storage = base.S3(
        access_key="access",
        secret_key="secret",
        region_name="in-mumbai",
        provider="garage",
        bucket_name="team-42-in-mumbai-backups",
        endpoint_url="https://s3.in-mumbai.example.test",
    )

    assert storage.endpoint_url == "https://s3.in-mumbai.example.test"
    boto3.client.assert_called_once_with(
        "s3",
        aws_access_key_id="access",
        aws_secret_access_key="secret",
        endpoint_url="https://s3.in-mumbai.example.test",
        region_name="in-mumbai",
        config="client-config",
    )


def test_custom_endpoint_is_a_complete_s3_configuration() -> None:
    config = S3Config(
        access_key="access",
        secret_key="secret",
        bucket="backups",
        provider="garage",
        region="in-mumbai",
        endpoint_url="https://s3.in-mumbai.example.test",
    )

    assert config.is_configured is True


def test_a_provider_update_can_explicitly_clear_the_managed_endpoint() -> None:
    config = bench_config()
    config.s3 = S3Config(
        access_key="garage-access",
        secret_key="garage-secret",
        bucket="managed-backups",
        provider="garage",
        region="in-mumbai",
        endpoint_url="https://s3.in-mumbai.example.test",
    )

    error = ConfigPatcher(
        config,
        {
            "s3": {
                "access_key": "aws-access",
                "secret_key": "aws-secret",
                "bucket": "customer-backups",
                "provider": "aws",
                "region": "us-east-1",
                "endpoint_url": "",
            }
        },
    ).apply()

    assert error is None
    assert config.s3.endpoint_url == ""


def test_s3_payload_tracks_the_custom_endpoint() -> None:
    config = bench_config()
    config.s3.endpoint_url = "https://s3.in-mumbai.example.test"

    assert SettingsPayload(config).s3["endpoint_url"] == "https://s3.in-mumbai.example.test"


def test_migration_backups_go_to_the_bucket_until_turned_off() -> None:
    config = bench_config()
    config.s3 = S3Config(
        access_key="access", secret_key="secret", bucket="backups", provider="aws", region="us-east-1"
    )
    assert config.s3.stores_migration_backups

    error = ConfigPatcher(config, {"s3": {"upload_migration_backups": False}}).apply()

    assert error is None
    assert not config.s3.stores_migration_backups
    assert SettingsPayload(config).s3["upload_migration_backups"] is False
    assert BenchConfig._from_dict(Toml.loads(config.dumps())).s3.upload_migration_backups is False


def test_upload_migration_backups_is_ignored_without_a_bucket() -> None:
    config = bench_config()
    config.s3 = S3Config(upload_migration_backups=True)

    assert not config.s3.stores_migration_backups


FRAPPE_REGIONS = {"Aradhya-Local": "https://s3.aradhya-local.example.test"}


def frappe_s3_update(region: str) -> dict:
    return {
        "s3": {
            "access_key": "garage-access",
            "secret_key": "garage-secret",
            "bucket": "3836-aradhya-local-media",
            "provider": "frappe",
            "region": region,
            "endpoint_url": "https://elsewhere.example.test",
        }
    }


def test_frappe_storage_takes_its_endpoint_from_central(monkeypatch) -> None:
    monkeypatch.setattr(CentralClient, "storage_regions", lambda self: FRAPPE_REGIONS)
    config = bench_config()

    error = ConfigPatcher(config, frappe_s3_update("Aradhya-Local")).apply()

    assert error is None
    assert config.s3.endpoint_url == "https://s3.aradhya-local.example.test"


def test_frappe_storage_refuses_a_region_central_does_not_serve(monkeypatch) -> None:
    monkeypatch.setattr(CentralClient, "storage_regions", lambda self: FRAPPE_REGIONS)

    error = ConfigPatcher(bench_config(), frappe_s3_update("elsewhere")).apply()

    assert error == "s3.region 'elsewhere' does not serve Frappe object storage."


def test_frappe_storage_reports_an_unreachable_central(monkeypatch) -> None:
    def unreachable(self):
        raise CentralClientError("Cannot reach Central")

    monkeypatch.setattr(CentralClient, "storage_regions", unreachable)

    error = ConfigPatcher(bench_config(), frappe_s3_update("Aradhya-Local")).apply()

    assert error == "Could not read Frappe storage regions from the dashboard: Cannot reach Central"


def test_frappe_is_offered_only_on_a_central_bench_without_asking_central(monkeypatch) -> None:
    monkeypatch.setattr(CentralClient, "forward", Mock(side_effect=AssertionError("Central was called")))
    config = bench_config()

    assert "frappe" not in [option["value"] for option in s3_provider_options(config)]

    config.central.enabled = True
    options = s3_provider_options(config)

    assert options[0] == {"value": "frappe", "label": "Frappe Cloud", "regions": []}


def frappe_regions_client():
    app = Quart(__name__)
    install_body_reader(app)
    app.register_blueprint(settings_bp, url_prefix="/api/v1/settings")
    return app.test_client()


def test_frappe_regions_route_lists_centrals_regions(monkeypatch) -> None:
    monkeypatch.setattr(CentralClient, "storage_regions", lambda self: FRAPPE_REGIONS)

    response = frappe_regions_client().get("/api/v1/settings/s3/frappe-regions")

    assert response.status_code == 200
    assert response.get_json() == ["Aradhya-Local"]


def test_frappe_regions_route_reports_an_unreachable_central(monkeypatch) -> None:
    def unreachable(self):
        raise CentralClientError("Cannot reach Central")

    monkeypatch.setattr(CentralClient, "storage_regions", unreachable)

    response = frappe_regions_client().get("/api/v1/settings/s3/frappe-regions")

    assert response.status_code == 502
    assert response.get_json()["error"]["message"] == (
        "Could not read Frappe storage regions from the dashboard: Cannot reach Central"
    )


def test_aws_regions_outside_the_original_list_need_no_custom_endpoint() -> None:
    for region in ("eu-west-3", "me-central-1", "me-south-1"):
        config = bench_config()
        update = {
            "s3": {
                "access_key": "aws-access",
                "secret_key": "aws-secret",
                "bucket": "backups",
                "provider": "aws",
                "region": region,
                "endpoint_url": "",
            }
        }

        assert ConfigPatcher(config, update).apply() is None
        assert base.build_endpoint_url("aws", region) == f"https://s3.{region}.amazonaws.com"


@pytest.mark.parametrize(
    ("provider", "endpoint_url", "style"),
    [("aws", "", "virtual"), ("aws", "https://s3.example.test", "path"), ("hetzner", "", "path")],
)
def test_bucket_subdomains_are_used_only_on_the_aws_endpoint(
    monkeypatch, provider: str, endpoint_url: str, style: str
) -> None:
    config = Mock(return_value="client-config")
    monkeypatch.setattr(base, "load_boto3", lambda: None)
    monkeypatch.setattr(base, "boto3", Mock())
    monkeypatch.setattr(base, "Config", config)

    base.S3(
        "access", "secret", "fsn1" if provider == "hetzner" else "us-east-1", provider, "bucket", endpoint_url
    )

    assert config.call_args.kwargs["s3"] == {"addressing_style": style}


def test_a_tls_failure_while_checking_the_bucket_says_why(monkeypatch) -> None:
    storage = base.S3.__new__(base.S3)
    storage.endpoint_url = "https://s3.example.test"
    storage.client = Mock()
    base.load_boto3()
    from botocore.exceptions import SSLError

    storage.client.head_bucket.side_effect = SSLError(
        endpoint_url=storage.endpoint_url, error="SSL validation failed"
    )

    with pytest.raises(base.S3IntegrationError, match="SSL validation failed"):
        storage.create_bucket_if_not_present("bucket")
