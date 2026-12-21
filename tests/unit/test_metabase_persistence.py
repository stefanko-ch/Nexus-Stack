"""Metabase's database survives a teardown.

Three places have to agree, and nothing fails when they do not: Metabase
starts empty and healthy. Until v0.93.1 the image wrote its database next to
the mounted directory instead of into it, and every teardown lost it.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

import yaml

from nexus_deploy.s3_restore import standard_targets

REPO_ROOT = Path(__file__).resolve().parents[2]
RESOURCE = "random_password.metabase_admin"


def _service() -> dict[str, list[str]]:
    compose = REPO_ROOT / "stacks" / "metabase" / "docker-compose.yml"
    service: dict[str, list[str]] = yaml.safe_load(compose.read_text())["services"]["metabase"]
    return service


def test_the_database_is_written_into_the_directory_the_teardown_saves() -> None:
    service = _service()
    env = dict(entry.split("=", 1) for entry in service["environment"])
    mounts = dict(volume.split(":")[:2] for volume in service["volumes"])
    _, rsync_targets = standard_targets()
    saved = {target.local_path for target in rsync_targets}

    database = PurePosixPath(env["MB_DB_FILE"])
    holding = [host for host, inside in mounts.items() if PurePosixPath(inside) in database.parents]
    assert len(holding) == 1, f"{database} is in no mounted directory: {mounts}"
    assert holding[0] in saved


def test_the_teardown_keeps_the_password_the_restored_database_holds() -> None:
    kind, name = RESOURCE.split(".")
    assert f'resource "{kind}" "{name}"' in (REPO_ROOT / "tofu/stack/main.tf").read_text()
    teardown = (REPO_ROOT / ".github/workflows/teardown.yml").read_text().replace("\\\n", " ")
    commands = re.findall(r"^\s*tofu destroy[^\n]*", teardown, re.M)
    assert len(commands) == 1, commands
    assert f"-exclude={RESOURCE} " in commands[0]
