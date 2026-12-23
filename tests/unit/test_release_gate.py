"""The release gate for the proven stacks (#712, phase 2).

`release-gate.yml` runs spin-up -> create -> teardown -> spin-up -> verify ->
teardown. Pinned here: the workflow's shape (the final teardown always runs,
both spin-ups use one token, every call hands over the lock), the teardown
being callable, the probe runner against a stand-in ssh, and that every
proven stack ships a probe.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
RUNNER = REPO_ROOT / ".github" / "scripts" / "run-lifecycle-probes.sh"
SERVICES = yaml.safe_load((REPO_ROOT / "services.yaml").read_text())["services"]
PROVEN = sorted(n for n, e in SERVICES.items() if e.get("tier") == "proven")


def _workflow(name: str) -> dict[Any, Any]:
    loaded = yaml.safe_load((WORKFLOWS / name).read_text())
    assert isinstance(loaded, dict)
    return loaded


# ---- the probes ------------------------------------------------------------------


def test_there_are_proven_stacks() -> None:
    assert PROVEN, "the parametrised tests below would check nothing"


@pytest.mark.parametrize("name", PROVEN)
def test_every_proven_stack_ships_a_lifecycle_probe(name: str) -> None:
    probe = REPO_ROOT / "stacks" / name / "lifecycle-probe.sh"
    assert probe.is_file(), (
        f"stacks/{name} is proven but has no lifecycle-probe.sh; the release gate "
        f"would fail on it. Write one with `create` and `verify`."
    )
    assert os.access(probe, os.X_OK), f"{probe.relative_to(REPO_ROOT)} is not executable"
    text = probe.read_text()
    assert "set -euo pipefail" in text
    for action in ("create", "verify"):
        assert action in text, f"{probe.relative_to(REPO_ROOT)} does not handle `{action}`"
    assert "unknown action" in text, "an unknown action must fail, not fall through to one"


# ---- the workflow ----------------------------------------------------------------


def test_the_gate_runs_the_cycle_in_order() -> None:
    jobs = _workflow("release-gate.yml")["jobs"]
    assert jobs["teardown-before"]["needs"] == "check"
    assert jobs["spin-up-create"]["needs"] == ["check", "teardown-before"]
    assert jobs["teardown-between"]["needs"] == "spin-up-create"
    assert jobs["spin-up-verify"]["needs"] == ["check", "teardown-between"]
    assert jobs["spin-up-create"]["with"]["lifecycle_probe"] == "create"
    assert jobs["spin-up-verify"]["with"]["lifecycle_probe"] == "verify"
    assert (
        jobs["spin-up-create"]["with"]["lifecycle_token"]
        == jobs["spin-up-verify"]["with"]["lifecycle_token"]
    ), "verify must look for what create wrote"


def test_the_final_teardown_runs_whatever_failed_before() -> None:
    job = _workflow("release-gate.yml")["jobs"]["teardown-final"]
    assert "always()" in job["if"], "a failed probe would otherwise leave a server running"
    assert set(job["needs"]) == {
        "check",
        "teardown-before",
        "spin-up-create",
        "teardown-between",
        "spin-up-verify",
    }
    assert "needs.teardown-before.result == 'success'" in job["if"], (
        "a running stack that could not be backed up must not be torn down here"
    )
    assert job["uses"] == "./.github/workflows/teardown.yml"


def test_every_called_lifecycle_workflow_is_told_the_gate_holds_the_lock() -> None:
    gate = _workflow("release-gate.yml")
    assert gate["concurrency"]["group"] == "infrastructure"
    called = [j for j in gate["jobs"].values() if "uses" in j]
    assert len(called) == 5
    for job in called:
        assert job["with"]["caller_holds_infrastructure_lock"] is True, job


def test_the_gate_deploys_its_own_stacks_apart_from_the_users_data() -> None:
    """#1049: the same stacks every time, an empty start, and neither the
    Control Plane's selection nor the stack's own backup touched."""
    jobs = _workflow("release-gate.yml")["jobs"]
    for name in ("spin-up-create", "spin-up-verify"):
        given = jobs[name]["with"]
        assert given["enabled_services"] == "${{ needs.check.outputs.services }}"
        assert given["keep_service_selection"] is True
        assert given["storage_area"] == "release-gate"
    assert jobs["spin-up-create"]["with"]["s3_persistence"] == "${{ 'false' }}"
    assert "s3_persistence" not in jobs["spin-up-verify"]["with"], "verify has to restore"


def test_each_teardown_writes_where_its_server_belongs() -> None:
    jobs = _workflow("release-gate.yml")["jobs"]
    assert "storage_area" not in jobs["teardown-before"]["with"], "that is the user's server"
    for name in ("teardown-between", "teardown-final"):
        assert jobs[name]["with"]["storage_area"] == "release-gate"
    steps = _workflow("teardown.yml")["jobs"]["teardown"]["steps"]
    snapshot = next(s for s in steps if s.get("name", "").startswith("Snapshot persistent state"))
    assert snapshot["env"]["NEXUS_STORAGE_AREA"] == "${{ inputs.storage_area }}"


def test_spin_up_passes_the_gate_inputs_on() -> None:
    steps = _workflow("spin-up.yml")["jobs"]["spin-up"]["steps"]
    envs = [s.get("env") or {} for s in steps]
    deploy = next(e for e in envs if "NEXUS_S3_PERSISTENCE" in e and "PERSISTENCE_S3_REGION" in e)
    assert deploy["NEXUS_STORAGE_AREA"] == "${{ inputs.storage_area }}"
    sync = next(e for e in envs if "ENABLED_SERVICES_INPUT" in e and "KEEP_SERVICE_SELECTION" in e)
    assert sync["KEEP_SERVICE_SELECTION"] == "${{ inputs.keep_service_selection }}"


def _gate_services(cwd: Path) -> subprocess.CompletedProcess[str]:
    script = REPO_ROOT / ".github" / "scripts" / "release-gate-services.py"
    return subprocess.run(
        [sys.executable, str(script)], cwd=cwd, capture_output=True, text=True, check=False
    )


def test_the_gate_deploys_the_core_and_the_proven_stacks() -> None:
    result = _gate_services(REPO_ROOT)
    assert result.returncode == 0, result.stderr
    services = yaml.safe_load((REPO_ROOT / "services.yaml").read_text())["services"]
    assert result.stdout.strip().split(",") == sorted(
        n for n, c in services.items() if c.get("core") is True or c.get("tier") == "proven"
    )


def test_the_gate_stops_when_nothing_is_proven(tmp_path: Path) -> None:
    (tmp_path / "services.yaml").write_text("services:\n  a:\n    core: true\n")
    result = _gate_services(tmp_path)
    assert result.returncode == 1
    assert "names no proven stack" in result.stderr


def test_the_gate_refuses_without_the_confirmation() -> None:
    gate = _workflow("release-gate.yml")
    run = gate["jobs"]["check"]["steps"][0]["run"]
    assert '"$CONFIRM" != "TEARDOWN"' in run
    assert "${{" not in run


# ---- the callable teardown ---------------------------------------------------------


def test_the_teardown_can_be_called_and_reads_inputs_either_way() -> None:
    text = (WORKFLOWS / "teardown.yml").read_text()
    assert "github.event.inputs" not in text, (
        "github.event.inputs is empty in a called workflow; use inputs.confirm"
    )
    on = _workflow("teardown.yml")[True]  # PyYAML reads the key `on` as True
    assert "confirm" in on["workflow_call"]["inputs"]
    assert "caller_holds_infrastructure_lock" in on["workflow_call"]["inputs"]


def test_the_spin_up_probe_step_fails_the_run_and_takes_its_inputs_from_env() -> None:
    steps = _workflow("spin-up.yml")["jobs"]["spin-up"]["steps"]
    step = next(s for s in steps if s.get("name") == "Lifecycle probe")
    assert step["if"] == "inputs.lifecycle_probe != ''"
    assert not step.get("continue-on-error"), "a failing probe is the gate failing"
    assert step["env"]["PROBE_ACTION"] == "${{ inputs.lifecycle_probe }}"
    assert "${{" not in step["run"]


# ---- the probe runner, against a stand-in ssh ----------------------------------------

_FAKE_SSH = """#!/usr/bin/env bash
# ssh -o BatchMode=yes nexus flock <lock> bash -s -- <action> <token>
# (probe on stdin)
calls_file="$(dirname "$0")/calls"
echo $(( $(cat "$calls_file" 2>/dev/null || echo 0) + 1 )) > "$calls_file"
if [ "$(cat "$calls_file")" -le "${DROP_FIRST:-0}" ]; then
  exit 255
fi
[ "$4" = flock ] || exit 9
echo "$5" >> "$(dirname "$0")/locks"
shift 6   # -o BatchMode=yes nexus flock <lock> bash ; leaves: -s -- action token
shift 2   # -s --
exec bash -s -- "$@"
"""


def _repo(tmp_path: Path, probes: dict[str, str], proven: list[str]) -> Path:
    repo = tmp_path / "repo"
    (repo / ".github" / "scripts").mkdir(parents=True)
    (repo / ".github" / "scripts" / "run-lifecycle-probes.sh").write_text(RUNNER.read_text())
    (repo / "services.yaml").write_text(
        yaml.safe_dump({"services": {n: {"tier": "proven"} for n in proven} | {"other": {}}})
    )
    for name, body in probes.items():
        (repo / "stacks" / name).mkdir(parents=True)
        (repo / "stacks" / name / "lifecycle-probe.sh").write_text(body)
    return repo


def _run(
    tmp_path: Path, repo: Path, action: str = "create", token: str = "gate-1-1", **env: str
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "ssh").write_text(_FAKE_SSH)
    (bin_dir / "ssh").chmod(0o755)
    (bin_dir / "sleep").write_text('#!/bin/sh\necho "$1" >> "$(dirname "$0")/slept"\n')
    (bin_dir / "sleep").chmod(0o755)
    # `timeout <s> ssh ...`: GNU timeout is not on macOS; this one just runs
    # the command, and exits 124 when told to by the test.
    (bin_dir / "timeout").write_text(
        '#!/bin/sh\nshift\n[ -n "$FAKE_TIMEOUT" ] && exit 124\nexec "$@"\n'
    )
    (bin_dir / "timeout").chmod(0o755)
    return subprocess.run(
        ["bash", ".github/scripts/run-lifecycle-probes.sh"],
        cwd=repo,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "PROBE_ACTION": action,
            "PROBE_TOKEN": token,
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
    )


_OK = 'echo "ran $1 with $2"\n'
_FAIL = 'echo "artefact gone"; exit 1\n'


def test_all_probes_passing_passes(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"a": _OK, "b": _OK}, ["a", "b"])
    result = _run(tmp_path, repo, "verify", "gate-7-1")
    assert result.returncode == 0, result.stdout
    assert "ran verify with gate-7-1" in result.stdout
    assert "all 2 proven stacks passed" in result.stdout


def test_one_failing_probe_fails_the_step_after_running_the_rest(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"a": _FAIL, "b": _OK}, ["a", "b"])
    result = _run(tmp_path, repo)
    assert result.returncode == 1
    assert "a: create failed" in result.stdout
    assert "ran create" in result.stdout, "b still ran"
    assert "1 passed, 1 failed" in result.stdout


def test_a_proven_stack_without_a_probe_fails(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"a": _OK}, ["a", "b"])
    result = _run(tmp_path, repo)
    assert result.returncode == 1
    assert "b: no stacks/b/lifecycle-probe.sh" in result.stdout


def test_no_proven_stack_at_all_fails(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {}, [])
    result = _run(tmp_path, repo)
    assert result.returncode == 1
    assert "names no proven stack" in result.stdout


@pytest.mark.parametrize(
    ("action", "token"), [("delete", "gate-1"), ("create", "x; rm -rf /"), ("create", "")]
)
def test_bad_action_or_token_is_refused(tmp_path: Path, action: str, token: str) -> None:
    repo = _repo(tmp_path, {"a": _OK}, ["a"])
    result = _run(tmp_path, repo, action, token)
    assert result.returncode == 2
    assert not (tmp_path / "bin" / "calls").exists(), "nothing reached the server"


def test_a_connection_that_drops_for_two_minutes_still_runs_the_probe(tmp_path: Path) -> None:
    """The drops of gate run 44587160177 went on for two and a half minutes (#1051)."""
    repo = _repo(tmp_path, {"a": _OK}, ["a"])
    result = _run(tmp_path, repo, DROP_FIRST="4")
    assert result.returncode == 0, result.stdout
    assert "a answered on attempt 5" in result.stdout
    slept = [int(s) for s in (tmp_path / "bin" / "slept").read_text().split()]
    assert slept == sorted(slept), "the pauses grow"
    assert sum(slept) >= 150


def test_a_connection_that_stays_down_fails_after_the_last_retry(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"a": _OK}, ["a"])
    result = _run(tmp_path, repo, DROP_FIRST="99")
    assert result.returncode == 1
    assert "a: create failed (exit 255)" in result.stdout
    assert (tmp_path / "bin" / "calls").read_text().strip() == "5"


def test_each_probe_gets_its_own_retries(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"a": _OK, "b": _OK}, ["a", "b"])
    result = _run(tmp_path, repo, DROP_FIRST="7")
    assert "a: create failed (exit 255)" in result.stdout
    assert "b answered on attempt 3" in result.stdout


def test_each_probe_runs_under_its_own_lock_on_the_server(tmp_path: Path) -> None:
    """A retry must not overlap the attempt whose session dropped, and one
    stack's hanging probe must not hold up the next stack's."""
    repo = _repo(tmp_path, {"a": _OK, "b": _OK}, ["a", "b"])
    _run(tmp_path, repo)
    locks = (tmp_path / "bin" / "locks").read_text().split()
    assert locks == ["/run/lock/nexus-probe-a", "/run/lock/nexus-probe-b"]


def test_a_probe_that_fails_on_its_own_is_not_retried(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"a": "exit 3\n"}, ["a"])
    result = _run(tmp_path, repo)
    assert "a: create failed (exit 3)" in result.stdout
    assert (tmp_path / "bin" / "calls").read_text().strip() == "1"


@pytest.mark.parametrize("name", PROVEN)
def test_a_docker_exec_fed_a_heredoc_keeps_stdin_open(name: str) -> None:
    """Without -i, docker exec does not pass stdin on: the heredoc is lost and
    `python3 -` runs nothing, which reads as a probe that passed."""
    probe = REPO_ROOT / "stacks" / name / "lifecycle-probe.sh"
    for line in probe.read_text().splitlines():
        if "docker exec" in line and "<<" in line:
            assert " -i " in line or " -i\t" in line, f"{probe.name}: {line.strip()}"


def test_a_probe_that_hangs_fails_instead_of_holding_the_gate(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"a": _OK}, ["a"])
    result = _run(tmp_path, repo, FAKE_TIMEOUT="1")
    assert result.returncode == 1
    assert "no answer within" in result.stdout
    assert "a: create failed (exit 124)" in result.stdout


# ---- the Kestra probe, against a stand-in curl and docker -------------------------

# Records the --config file curl was handed, the way curl reads it: after the
# command that named it has started. A config that cannot be read fails with
# curl's own exit code for that (26, read error). The method and URL of each
# request are recorded too, so a test can check what was asked for.
_FAKE_CURL = """#!/bin/bash
cfg=""
method=GET
url=""
while [ $# -gt 0 ]; do
  case "$1" in
    --config) cfg=$2; shift 2 ;;
    -X) method=$2; shift 2 ;;
    -o|-w|-H|--data-binary|--max-time) shift 2 ;;
    http*) url=$1; shift ;;
    *) shift ;;
  esac
done
cat "$cfg" > "$STUB_DIR/config" 2>/dev/null || exit 26
echo "$method $url" >> "$STUB_DIR/requests"
printf '%s' "$STUB_OUT"
"""
_FLOW_URL = "http://localhost:8085/api/v1/flows/nexus.releasegate/lifecycle_probe"


def _run_kestra_probe(tmp_path: Path, action: str, out: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(_FAKE_CURL)
    (bin_dir / "docker").write_text("#!/bin/bash\necho kestra\n")
    for tool in ("curl", "docker"):
        (bin_dir / tool).chmod(0o755)
    env_file = tmp_path / "kestra.env"
    env_file.write_text("KESTRA_ADMIN_USER=nexus-admin\nKESTRA_ADMIN_PASSWORD=pw-from-env\n")
    return subprocess.run(
        ["bash", str(REPO_ROOT / "stacks" / "kestra" / "lifecycle-probe.sh"), action, "gate-7"],
        capture_output=True,
        text=True,
        timeout=30,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "KESTRA_PROBE_ENV_FILE": str(env_file),
            "STUB_DIR": str(tmp_path),
            "STUB_OUT": out,
        },
    )


def test_the_kestra_probe_hands_curl_a_readable_login(tmp_path: Path) -> None:
    """The first gate runs failed with "cannot read config from '/dev/fd/63'":
    the login sat in a process substitution stored in a variable, which is
    closed by the time a later curl reads it."""
    result = _run_kestra_probe(tmp_path, "create", "200")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "kestra: saved flow nexus.releasegate.lifecycle_probe" in result.stdout
    assert (tmp_path / "config").read_text() == 'user = "nexus-admin:pw-from-env"\n'
    assert (tmp_path / "requests").read_text() == f"PUT {_FLOW_URL}\n"


def test_the_kestra_probe_verify_reads_the_flow_back(tmp_path: Path) -> None:
    result = _run_kestra_probe(tmp_path, "verify", 'description: "release gate gate-7"')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "kestra: flow survived, API answers" in result.stdout
    assert (tmp_path / "requests").read_text() == f"GET {_FLOW_URL}?source=true\n"


def test_the_kestra_probe_verify_rejects_another_runs_flow(tmp_path: Path) -> None:
    result = _run_kestra_probe(tmp_path, "verify", 'description: "release gate gate-6"')
    assert result.returncode == 1
    assert "is not the one this run saved" in result.stdout


def test_the_kestra_probe_keeps_the_password_out_of_its_output(tmp_path: Path) -> None:
    result = _run_kestra_probe(tmp_path, "create", "200")
    assert "pw-from-env" not in result.stdout + result.stderr


def test_no_probe_stores_a_process_substitution() -> None:
    """`X=(... <(...))` or `X=<(...)` keeps a /dev/fd path whose pipe is
    closed once the assignment ends; every later reader fails."""
    for name in PROVEN:
        probe = REPO_ROOT / "stacks" / name / "lifecycle-probe.sh"
        for line in probe.read_text().splitlines():
            if line.strip().startswith("#"):
                continue
            assert not re.search(r"^\s*[A-Za-z_]\w*=\(?[^)]*<\(", line), (
                f"{probe.name}: {line.strip()}"
            )


def test_every_curl_in_a_probe_is_bounded() -> None:
    for name in PROVEN:
        probe = REPO_ROOT / "stacks" / name / "lifecycle-probe.sh"
        for line in probe.read_text().splitlines():
            if line.strip().startswith("#"):
                continue
            if "curl " in line and "docker exec" not in line:
                assert "--max-time" in line, f"{probe.name}: {line.strip()}"
