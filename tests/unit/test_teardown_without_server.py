"""A teardown of a stack that is already down backs nothing up and goes on.

The release gate starts with a teardown (#1049). On a stack that was down it
failed in the snapshot step, which could not reach a server that did not
exist. The step under test reads the OpenTofu state first.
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


def _index(name: str) -> int:
    return next(i for i, s in enumerate(STEPS) if s.get("name", "").startswith(name))


def _run(tmp_path: Path, tofu: str) -> tuple[subprocess.CompletedProcess[str], str]:
    (tmp_path / "tofu" / "stack").mkdir(parents=True)
    (tmp_path / "tofu" / ".r2-credentials").write_text(
        "R2_ACCESS_KEY_ID=a\nR2_SECRET_ACCESS_KEY=b\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "tofu"
    fake.write_text(
        '#!/bin/bash\n[ "$*" = "state list" ] || { echo "unexpected: $*" >&2; exit 9; }\n'
        f"{tofu}\n"
    )
    fake.chmod(0o755)
    output = tmp_path / "output"
    output.touch()
    result = subprocess.run(
        ["bash", "-e", "-c", STEPS[_index("Look for a server")]["run"]],
        cwd=tmp_path,
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        check=False,
    )
    return result, output.read_text()


def test_a_server_in_the_state_is_backed_up(tmp_path: Path) -> None:
    result, output = _run(tmp_path, "printf 'hcloud_firewall.main\\nhcloud_server.main\\n'")
    assert result.returncode == 0, result.stderr
    assert output == "present=true\n"


@pytest.mark.parametrize("state", ["", "random_password.kestra_admin", "hcloud_server.main2"])
def test_without_a_server_there_is_nothing_to_back_up(tmp_path: Path, state: str) -> None:
    result, output = _run(tmp_path, f"echo '{state}'")
    assert result.returncode == 0, result.stderr
    assert output == "present=false\n"
    assert "backs nothing up" in result.stdout


def test_an_unreadable_state_stops_the_teardown(tmp_path: Path) -> None:
    """Read as "no server", it would skip the backup of a running stack."""
    result, output = _run(tmp_path, "echo 'state unavailable' >&2; exit 1")
    assert result.returncode == 1
    assert output == ""
    assert "Could not read the OpenTofu state" in result.stdout


def test_only_an_explicit_no_skips_the_backup() -> None:
    look, snapshot, destroy = (
        _index("Look for a server"),
        _index("Snapshot persistent state"),
        _index("Teardown Hetzner infrastructure only"),
    )
    assert _index("Initialize OpenTofu") < look < snapshot < destroy
    assert STEPS[look]["id"] == "server"
    assert "continue-on-error" not in STEPS[look]
    assert STEPS[snapshot]["if"] == "steps.server.outputs.present != 'false'"
    assert "if" not in STEPS[destroy], "what an earlier teardown left behind is still removed"


def test_the_state_address_is_the_servers() -> None:
    main = (REPO_ROOT / "tofu" / "stack" / "main.tf").read_text()
    block = main.split('resource "hcloud_server" "main" {', 1)[1].split("\n}\n", 1)[0]
    assert "\n  count" not in block
    assert "\n  for_each" not in block
