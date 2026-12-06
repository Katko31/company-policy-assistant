"""Docker Compose wiring that no unit test of the code itself can see.

The analytics route test passes the same temporary directory to the writer and
the API, so it stays green whatever the containers share. In the `full`
profile the API once had no access to the consumer's volume and answered
200 with zero requests while the dataset was full.
"""

from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"


def test_the_api_reads_the_volume_the_consumer_writes() -> None:
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    reader = services["app"]
    writer = services["consumer"]
    events_path = writer["environment"]["EVENTS_DATA_PATH"]
    assert reader["environment"]["EVENTS_DATA_PATH"] == events_path
    assert events_path.startswith("/")
    assert f"events:{events_path}:ro" in reader["volumes"]
    assert f"events:{events_path}" in writer["volumes"]


OBSERVABILITY = {"otel-collector", "tempo", "prometheus", "grafana"}
ROOT = COMPOSE.parent


def _services() -> dict[str, dict[str, object]]:
    services: dict[str, dict[str, object]] = yaml.safe_load(COMPOSE.read_text())["services"]
    return services


def test_observability_runs_in_its_own_profile() -> None:
    services = _services()
    for name in OBSERVABILITY:
        assert services[name]["profiles"] == ["observability"], name


def test_telemetry_is_never_a_dependency() -> None:
    """The exporters drop data when the Collector is down; nothing may wait for it."""
    for name, service in _services().items():
        if name in OBSERVABILITY:
            continue
        depends = service.get("depends_on") or {}
        assert not set(depends) & OBSERVABILITY, name  # type: ignore[arg-type]


def test_containers_export_to_the_collector_it_runs() -> None:
    """Telemetry follows OTEL_ENABLED, off by default; the address defaults to
    the Collector's service name.

    It was hardcoded to "true": the `full` profile alone, which has no
    Collector, exported into the void, and nothing could switch it off.
    """
    services = _services()
    config = yaml.safe_load((ROOT / "observability/otel-collector.yaml").read_text())
    grpc = config["receivers"]["otlp"]["protocols"]["grpc"]["endpoint"]
    port = grpc.rsplit(":", 1)[1]
    for name in ("app", "worker", "beat", "consumer"):
        environment = services[name]["environment"]
        assert environment["OTEL_ENABLED"] == "${OTEL_ENABLED:-false}", name  # type: ignore[index]
        assert (
            environment["OTLP_ENDPOINT"]  # type: ignore[index]
            == f"${{CONTAINER_OTLP_ENDPOINT:-http://otel-collector:{port}}}"
        ), name


def test_up_all_switches_telemetry_on_with_the_collector() -> None:
    """The only target that starts both profiles is the one that enables export."""
    makefile = (ROOT / "Makefile").read_text()
    commands = [line.strip() for line in makefile.splitlines() if "docker compose" in line]
    for command in commands:
        has_collector = "--profile observability" in command and "--profile full" in command
        if has_collector and " up " in f"{command} ":
            assert command.startswith("OTEL_ENABLED=true "), command
        else:
            assert "OTEL_ENABLED=true" not in command, command
    assert any(c.startswith("OTEL_ENABLED=true ") for c in commands)


def test_collector_sends_traces_to_tempo_and_metrics_to_prometheus() -> None:
    collector = yaml.safe_load((ROOT / "observability/otel-collector.yaml").read_text())
    prometheus = yaml.safe_load((ROOT / "observability/prometheus.yml").read_text())
    tempo = yaml.safe_load((ROOT / "observability/tempo.yaml").read_text())

    tempo_grpc = tempo["distributor"]["receivers"]["otlp"]["protocols"]["grpc"]["endpoint"]
    exporter = collector["exporters"]["otlp/tempo"]["endpoint"]
    assert exporter == f"tempo:{tempo_grpc.rsplit(':', 1)[1]}"

    metrics_port = collector["exporters"]["prometheus"]["endpoint"].rsplit(":", 1)[1]
    targets = [
        target
        for job in prometheus["scrape_configs"]
        for static in job.get("static_configs", [])
        for target in static["targets"]
    ]
    assert f"otel-collector:{metrics_port}" in targets
    # Exemplars, the links from a latency graph to its traces, need both.
    assert collector["exporters"]["prometheus"]["enable_open_metrics"] is True
    assert "--enable-feature=exemplar-storage" in _services()["prometheus"]["command"]  # type: ignore[operator]


def test_exemplars_are_scraped_faster_than_they_are_replaced() -> None:
    """The Collector shows an exemplar only until the next export of its series."""
    from app.core.config import Settings

    prometheus = yaml.safe_load((ROOT / "observability/prometheus.yml").read_text())
    (job,) = [j for j in prometheus["scrape_configs"] if j["job_name"] == "otel-collector"]
    scrape_seconds = float(job["scrape_interval"].removesuffix("s"))
    export_seconds = Settings(_env_file=None).otel_metric_export_interval_seconds  # type: ignore[call-arg]
    assert scrape_seconds < export_seconds


def test_observability_ports_are_local_only() -> None:
    """Grafana runs without a login; it must not be reachable from the network."""
    for name in OBSERVABILITY:
        for port in _services()[name].get("ports", []):  # type: ignore[attr-defined]
            assert str(port).startswith("127.0.0.1:"), (name, port)


def test_images_are_pinned() -> None:
    for name, service in _services().items():
        image = service.get("image")
        if image is None:
            continue
        assert ":" in str(image) and not str(image).endswith(":latest"), name


def test_mounted_configuration_exists() -> None:
    for name in OBSERVABILITY:
        for volume in _services()[name].get("volumes", []):  # type: ignore[attr-defined]
            source = str(volume).split(":", 1)[0]
            if source.startswith("./"):
                assert (ROOT / source).exists(), (name, source)
