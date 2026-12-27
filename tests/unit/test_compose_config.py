"""Docker Compose accepts every stack's compose file (#719).

``check-yaml`` skips these files, so a misspelt key or a malformed
``depends_on`` used to surface on the server, in the middle of a deploy.
Here ``docker compose config`` reads all of them, with the ``.env`` files
the deploy itself renders from placeholder values. It needs the compose
plugin, but no Docker daemon.

A variable that no renderer provides is a failure as well: compose only
warns, and the container then starts with an empty value. A misspelt name
with a ``:-`` fallback is not caught, because it resolves.

None of this starts a container. That a file is valid does not mean that
the stack works.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from nexus_deploy.config import NexusConfig
from nexus_deploy.infisical import BootstrapEnv
from nexus_deploy.orchestrator import Orchestrator
from nexus_deploy.service_env import render_all_env_files

REPO_ROOT = Path(__file__).resolve().parents[2]
STACKS = sorted(p.parent.name for p in REPO_ROOT.glob("stacks/*/docker-compose.yml"))

# Networks that the deploy creates before compose-up (compose_runner.py).
# Any other external network makes compose-up fail.
DEPLOY_NETWORKS = {"app-network", "ollama-internal"}

# The renderers refuse values a service could not start with, so the
# placeholders have to pass as real ones. One value fits most rules.
_PLACEHOLDER = "Aa1" + "b" * 40
_KEY_32_BYTES = base64.b64encode(b"x" * 32).decode()
_PLACEHOLDERS = {
    "bookstack_app_key": "b" * 32,
    "langfuse_encryption_key": "a1" * 32,
    "marmot_encryption_key": _KEY_32_BYTES,
    "openbao_unseal_key": "a1" * 32,
    "testgen_jwt_key": _KEY_32_BYTES,
}


def _have_compose() -> bool:
    try:
        return subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0
    except FileNotFoundError:
        return False


# In CI a missing compose must fail, not skip: this is the only check the
# compose files get before they reach a server.
pytestmark = pytest.mark.skipif(
    not os.environ.get("CI") and not _have_compose(), reason="needs docker compose"
)


def _config() -> NexusConfig:
    values = {
        name: "https://example.com" if name.endswith("endpoint") else _PLACEHOLDER
        for name in NexusConfig.model_fields
    }
    return NexusConfig(**{**values, **_PLACEHOLDERS})


def _bootstrap_env() -> BootstrapEnv:
    return BootstrapEnv(
        domain="example.com",
        admin_email="admin@example.com",
        forgejo_user_email="user@example.com",
        forgejo_user_username="user",
        forgejo_repo_owner="user",
        repo_name="workspace",
        om_principal_domain="example.com",
        woodpecker_forgejo_client="client",
        woodpecker_forgejo_secret="secret",
        monitoring_endpoint="https://monitoring.example.com",
        monitoring_token="token",
        tenant_id="tenant",
    )


def _global_env(config: NexusConfig, env: BootstrapEnv) -> dict[str, str]:
    """The variables of the server's stacks/.env, from the phase that writes it."""
    services = yaml.safe_load((REPO_ROOT / "services.yaml").read_text())["services"]
    images: dict[str, str] = {}
    for name, entry in services.items():
        if entry.get("image"):
            images[name] = entry["image"]
        images.update(entry.get("support_images") or {})
    orchestrator = Orchestrator(
        config=config,
        bootstrap_env=env,
        enabled_services=STACKS,
        repo_name="workspace",
        forgejo_repo_owner="user",
        project_id="project",
        infisical_token="token",
        domain="example.com",
        user_email="user@example.com",
        image_versions_json=json.dumps(images),
    )
    with patch("nexus_deploy.orchestrator.subprocess.run") as run:
        result = orchestrator._phase_global_env()
    assert result.status == "ok", result.detail
    lines = run.call_args.kwargs["input"].splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))


def _compose_config(file: Path, env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "--file", str(file), "config", "--format", "json"],
        # Nothing from the machine's own environment may fill a gap.
        env={"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"), **env},
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="module")
def results(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, subprocess.CompletedProcess[str]]:
    stacks = tmp_path_factory.mktemp("compose") / "stacks"
    # A leftover .env in the checkout must not provide what the deploy does not.
    shutil.copytree(REPO_ROOT / "stacks", stacks, ignore=shutil.ignore_patterns(".env"))
    config, env = _config(), _bootstrap_env()
    rendered = render_all_env_files(config, env, STACKS, stacks_dir=stacks)
    assert not [s for s in rendered.services if s.status in ("failed", "skipped-guard")]
    global_env = _global_env(config, env)
    (stacks / ".env").write_text("".join(f"{k}={v}\n" for k, v in global_env.items()))
    with ThreadPoolExecutor(8) as pool:
        done = pool.map(
            lambda s: _compose_config(stacks / s / "docker-compose.yml", global_env), STACKS
        )
        return dict(zip(STACKS, done, strict=True))


def _parsed(results: dict[str, subprocess.CompletedProcess[str]], stack: str) -> dict[str, Any]:
    if results[stack].returncode != 0:
        pytest.skip("not a valid compose file, reported by test_compose_accepts_the_file")
    parsed: dict[str, Any] = json.loads(results[stack].stdout)
    return parsed


@pytest.mark.parametrize("stack", STACKS)
def test_compose_accepts_the_file(
    results: dict[str, subprocess.CompletedProcess[str]], stack: str
) -> None:
    done = results[stack]
    assert done.returncode == 0, f"stacks/{stack}/docker-compose.yml: {done.stderr}"
    unset = sorted(set(re.findall(r'The \\*"(\w+)\\*" variable is not set', done.stderr)))
    assert not unset, (
        f"stacks/{stack}/docker-compose.yml reads {unset}, which neither the stack's .env "
        "(service_env.py) nor the global one provides. A `$` meant for the container's "
        "shell is written `$$`, in comments inside a command too."
    )
    # Anything else compose has to say, such as an obsolete key.
    assert not done.stderr.strip(), f"stacks/{stack}/docker-compose.yml: {done.stderr}"


def _one_shot_services(services: dict[str, Any]) -> set[str]:
    """Containers meant to finish: `-init` by name, or awaited as completed."""
    awaited = {
        name
        for service in services.values()
        for name, condition in (service.get("depends_on") or {}).items()
        if condition.get("condition") == "service_completed_successfully"
    }
    return awaited | {name for name in services if name.endswith("-init")}


@pytest.mark.parametrize("stack", STACKS)
def test_every_service_states_how_it_restarts(
    results: dict[str, subprocess.CompletedProcess[str]], stack: str
) -> None:
    services = _parsed(results, stack)["services"]
    one_shot = _one_shot_services(services)
    for name, service in services.items():
        restart = str(service.get("restart"))
        if name in one_shot:
            assert restart == "no" or restart.startswith("on-failure"), (
                f'{stack}/{name} runs once, so it needs `restart: "no"` or `on-failure:N`, '
                f"not {restart}"
            )
        else:
            assert restart == "unless-stopped", (
                f"{stack}/{name} needs `restart: unless-stopped`, not {restart}"
            )


@pytest.mark.parametrize("stack", STACKS)
def test_every_service_is_on_a_network_that_will_exist(
    results: dict[str, subprocess.CompletedProcess[str]], stack: str
) -> None:
    parsed = _parsed(results, stack)
    for name, service in parsed["services"].items():
        networks = set(service.get("networks") or {})
        # Compose puts a service that names no network on `default`.
        assert networks - {"default"}, (
            f"{stack}/{name} must join `app-network` or the stack's internal network"
        )
    external = set()
    for key, network in (parsed.get("networks") or {}).items():
        shared = {key, network.get("name")} & DEPLOY_NETWORKS
        assert not shared or network.get("external"), (
            f"{stack}: {shared} is created by the deploy, declare it `external: true`"
        )
        if network.get("external"):
            external.add(network.get("name") or key)
    assert external <= DEPLOY_NETWORKS, f"{stack}: nothing creates {external - DEPLOY_NETWORKS}"
    assert "app-network" in external, f"{stack}: no service can be reached on app-network"
