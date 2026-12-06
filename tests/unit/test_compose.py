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
