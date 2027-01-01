"""The Flink stack's SQL Gateway (#297).

The gateway has no login and runs any SQL it is given, so what keeps it
safe is that only containers on app-network reach it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def _services() -> dict[str, Any]:
    compose = yaml.safe_load((REPO_ROOT / "stacks/flink/docker-compose.yml").read_text())
    services: dict[str, Any] = compose["services"]
    return services


def _properties(service: dict[str, Any]) -> dict[str, str]:
    lines = service["environment"]["FLINK_PROPERTIES"].splitlines()
    return dict(line.split(": ", 1) for line in lines if line)


def test_gateway_is_reachable_only_from_the_docker_network() -> None:
    gateway = _services()["flink-sql-gateway"]
    assert "ports" not in gateway
    assert gateway["networks"] == ["app-network"]

    declared = yaml.safe_load((REPO_ROOT / "services.yaml").read_text())["services"]
    public = {name: entry["port"] for name, entry in declared.items() if name.startswith("flink")}
    assert public == {"flink": 8081}


def test_gateway_does_not_get_the_object_storage_keys() -> None:
    gateway = _services()["flink-sql-gateway"]
    assert "env_file" not in gateway
    assert "volumes" not in gateway
    assert list(gateway["environment"]) == ["FLINK_PROPERTIES"]


def test_gateway_runs_the_clusters_image_and_points_at_its_jobmanager() -> None:
    # The same image: the gateway plans a query with its own connectors.
    services = _services()
    gateway, jobmanager = services["flink-sql-gateway"], services["flink-jobmanager"]
    assert gateway["image"] == jobmanager["image"]

    properties = _properties(gateway)
    assert properties["rest.address"] == jobmanager["hostname"]
    # 8081 is Flink's default, which the JobManager does not change.
    assert properties["rest.port"] == "8081"
    assert "rest.port" not in _properties(jobmanager)


def test_gateway_listens_where_its_check_and_the_docs_look() -> None:
    gateway = _services()["flink-sql-gateway"]
    properties = _properties(gateway)
    port = properties["sql-gateway.endpoint.rest.port"]
    assert properties["sql-gateway.endpoint.rest.bind-address"] == "0.0.0.0"  # noqa: S104
    assert f"localhost:{port}/" in gateway["healthcheck"]["test"][1]

    address = f"http://{gateway['container_name']}:{port}"
    assert address in (REPO_ROOT / "docs/stacks/flink.md").read_text()
