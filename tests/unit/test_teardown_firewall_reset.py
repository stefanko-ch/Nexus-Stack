"""A teardown that did not reset the firewall rules is not green.

The next spin-up opens every port whose rule is still enabled in D1. The
step used to read the database name from the control-plane state and, when
that failed, skipped the reset and exited zero.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
STEPS: list[dict[str, Any]] = yaml.safe_load(
    (REPO_ROOT / ".github" / "workflows" / "teardown.yml").read_text()
)["jobs"]["teardown"]["steps"]
(RESET,) = [s for s in STEPS if "UPDATE firewall_rules" in s.get("run", "")]


def _run(tmp_path: Path, failing: str = "nothing") -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the step with an npx that fails on the statement containing `failing`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    calls.touch()
    npx = bin_dir / "npx"
    npx.write_text(
        f'#!/bin/bash\necho "$*" >> "{calls}"\n'
        f'case "$*" in *"{failing}"*) echo "d1 unavailable" >&2; seq 100000 >&2; exit 1 ;; esac\n'
    )
    # An unreadable control-plane state must not matter to this step.
    tofu = bin_dir / "tofu"
    tofu.write_text("#!/bin/bash\nexit 1\n")
    for fake in (npx, tofu):
        fake.chmod(0o755)
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", RESET["run"]],
        cwd=tmp_path,
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "DOMAIN": "lab.example.com"},
        capture_output=True,
        text=True,
        check=False,
    )
    return result, calls.read_text()


def test_resets_the_rules_of_this_stacks_database(tmp_path: Path) -> None:
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    reset, timestamp = calls.splitlines()
    assert "d1 execute nexus-lab-example-com-db --remote" in reset
    assert "UPDATE firewall_rules SET enabled = 0, deployed = 0" in reset
    assert "last_teardown" in timestamp
    assert "all ports closed" in result.stdout


def test_a_failed_reset_fails_the_teardown(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "firewall_rules")
    assert result.returncode == 1
    assert "::error title=firewall-reset::" in result.stdout
    assert "d1 unavailable" in result.stdout
    assert "all ports closed" not in result.stdout
    assert "last_teardown" in calls, "the teardown happened, so its time is still recorded"


def test_a_failed_timestamp_does_not_keep_the_ports_open(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "last_teardown")
    assert result.returncode == 1
    assert "UPDATE firewall_rules" in calls
    assert "all ports closed" in result.stdout
    assert "timestamp written" not in result.stdout


@pytest.mark.parametrize("key", ["if", "continue-on-error"])
def test_the_step_is_neither_optional_nor_ignored(key: str) -> None:
    assert key not in RESET


def test_the_derived_name_is_the_one_the_control_plane_creates() -> None:
    main = (REPO_ROOT / "tofu" / "control-plane" / "main.tf").read_text()
    assert 'resource_prefix = "nexus-${replace(var.domain, ".", "-")}"' in main
    database = main.split('resource "cloudflare_d1_database" "nexus" {', 1)[1].split("}\n}", 1)[0]
    assert 'name       = "${local.resource_prefix}-db"' in database
