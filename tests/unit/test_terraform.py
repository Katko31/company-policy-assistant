"""Wiring between Terraform, Compose, the Makefile and the application.

`make tf-check` checks the Terraform code on its own and the LocalStack test
checks what it created. Neither sees the glue: which values Compose hands to
Terraform, which credentials reach it, which services wait for it, and which
Terraform version the Makefile and Compose each run.
"""

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
TERRAFORM = ROOT / "infra" / "terraform"
LOCAL_ENV = TERRAFORM / "envs" / "local"


def _services() -> dict[str, dict[str, Any]]:
    services: dict[str, dict[str, Any]] = yaml.safe_load((ROOT / "docker-compose.yml").read_text())[
        "services"
    ]
    return services


def _terraform_files() -> list[Path]:
    return sorted(TERRAFORM.rglob("*.tf"))


def test_terraform_gets_the_stream_name_and_region_the_application_reads() -> None:
    # The application reads AWS_REGION and KINESIS_STREAM_NAME from .env; the
    # stream must be created under exactly those, with no fallback to a value
    # the application might not share.
    services = _services()
    environment = services["terraform"]["environment"]
    assert environment["TF_VAR_stream_name"].startswith("${KINESIS_STREAM_NAME:?")
    assert environment["TF_VAR_region"].startswith("${AWS_REGION:?")
    assert services["localstack"]["environment"]["AWS_DEFAULT_REGION"].startswith("${AWS_REGION:?")
    for name in ("app", "consumer"):
        endpoint = services[name]["environment"]["KINESIS_ENDPOINT_URL"]
        assert environment["TF_VAR_localstack_endpoint"] == endpoint, name


def test_terraform_never_sees_real_credentials() -> None:
    # .env may hold real AWS keys. `environment` would override them, but an
    # env_file would still pass every other AWS_* variable (a profile, a
    # session token) into the process.
    terraform = _services()["terraform"]
    assert "env_file" not in terraform
    assert terraform["environment"]["AWS_ACCESS_KEY_ID"] == "test"
    assert terraform["environment"]["AWS_SECRET_ACCESS_KEY"] == "test"


def test_every_aws_service_used_points_at_localstack() -> None:
    # A resource of a service without an endpoint override would go to the
    # real AWS endpoint. Adding one fails here until the override is added.
    used = {
        match.group(1)
        for path in _terraform_files()
        for match in re.finditer(r'^resource\s+"aws_([a-z0-9]+)_', path.read_text(), re.M)
    }
    providers = (LOCAL_ENV / "providers.tf").read_text()
    block = re.search(r"endpoints\s*\{(.*?)\}", providers, re.S)
    assert block is not None
    overridden = set(re.findall(r"^\s*([a-z0-9]+)\s*=\s*var\.localstack_endpoint", block[1], re.M))
    assert used, "no AWS resources found: the pattern is out of date"
    assert used <= overridden, used - overridden


def test_local_environment_variables_have_no_defaults() -> None:
    # A default would let the stream be created without Compose's values.
    assert not re.search(r"^\s*default\s*=", (LOCAL_ENV / "variables.tf").read_text(), re.M)


def test_makefile_and_compose_run_the_same_terraform() -> None:
    makefile = (ROOT / "Makefile").read_text()
    match = re.search(r"^TF_IMAGE := (\S+)$", makefile, re.M)
    assert match is not None
    assert _services()["terraform"]["image"] == match[1]
    required = re.search(
        r'required_version\s*=\s*">= ([0-9.]+)', (LOCAL_ENV / "versions.tf").read_text()
    )
    assert required is not None
    image_version = match[1].rsplit(":", 1)[1].split(".")
    assert image_version[:2] == required[1].split(".")[:2]


def test_whatever_needs_the_stream_waits_for_terraform() -> None:
    services = _services()
    assert services["terraform"]["depends_on"]["localstack"]["condition"] == "service_healthy"
    assert services["terraform"]["restart"] == "no"
    assert (
        services["consumer"]["depends_on"]["terraform"]["condition"]
        == "service_completed_successfully"
    )
    # The API starts without the stream (/health says "degraded"), so the
    # targets that need it start Terraform explicitly -- and must then wait for
    # its exit code: a stream left by an earlier run or a half-failed apply
    # answers /health with "ok" while the current configuration did not apply.
    makefile = (ROOT / "Makefile").read_text()
    wait = "$(MAKE) --no-print-directory wait-terraform TF_CONTAINER="
    assert "up -d\n\t@$(MAKE) --no-print-directory wait-healthy" in makefile  # make up
    assert f'policy-localstack"\n\t@{wait}policy-terraform\n' in makefile  # make up
    assert f"localstack terraform app\n\t@{wait}policy-terraform\n" in makefile  # smoke
    assert f"localstack terraform app worker \\\n\t\t&& {wait}" in makefile  # e2e
    recipe = makefile.split("\nwait-terraform:\n", 1)[1].split("\n\n", 1)[0]
    assert "docker inspect" in recipe and "$(TF_CONTAINER)" in recipe
    assert '"exited 0") break' in recipe
    assert "$(WAIT_SECONDS)" in recipe
    # Host tools beyond POSIX sh and docker: GNU `timeout` is missing on macOS.
    assert "timeout " not in recipe


def test_state_and_plugins_live_on_the_volume_not_in_the_repository() -> None:
    terraform = _services()["terraform"]
    assert "./infra/terraform:/infra:ro" in terraform["volumes"]
    assert "terraform-state:/state" in terraform["volumes"]
    assert terraform["environment"]["TF_DATA_DIR"].startswith("/state/")
    assert 'path=/state/terraform.tfstate"' in (TERRAFORM / "run.sh").read_text()
    assert "-lockfile=readonly" in (TERRAFORM / "run.sh").read_text()
    assert (LOCAL_ENV / ".terraform.lock.hcl").is_file()
