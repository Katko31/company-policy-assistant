"""The stream Terraform creates is the stream the application uses.

`make up` applies infra/terraform/envs/local to LocalStack. This reads the
result through the application's own client and settings, so it fails if the
stream is missing, was created under another name or in another region, or
differs from what the module declares. Read-only: tests never publish to the
configured stream.
"""

import pytest

from app.integrations.streaming.kinesis_client import kinesis_client
from tests.conftest import localstack_port_is_open, skip_or_fail_without_localstack
from tests.fixtures.kinesis import localstack_settings

pytestmark = pytest.mark.localstack


async def test_configured_stream_exists_as_terraform_declares_it(
    request: pytest.FixtureRequest,
) -> None:
    if not localstack_port_is_open():
        skip_or_fail_without_localstack(request.config, "LocalStack is not running; 'make up'")

    settings = localstack_settings()
    async with kinesis_client(settings) as client:
        response = await client.describe_stream_summary(StreamName=settings.kinesis_stream_name)
    summary = response["StreamDescriptionSummary"]

    assert summary["StreamStatus"] == "ACTIVE"
    assert f":{settings.aws_region}:" in summary["StreamARN"]
    # The values in infra/terraform/modules/event_stream (defaults, which
    # envs/local does not override).
    assert summary["RetentionPeriodHours"] == 24
    assert summary["EncryptionType"] == "KMS"
    assert summary.get("KeyId") == "alias/aws/kinesis"
    assert summary["OpenShardCount"] == 1
    assert summary["StreamModeDetails"]["StreamMode"] == "PROVISIONED"
