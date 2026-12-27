"""Which examples a workspace gets is the stack owner's choice (#932).

The choice travels from the Control Plane's Settings page through D1 and
spin-up.yml to the seeder. The Pages Function has its own tests in
control-plane/test/workspace-seeds.test.mjs.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from nexus_deploy.seeder import SEED_GROUPS_ENV, SeedChoice, list_seed_files, parse_seed_choice

REPO_ROOT = Path(__file__).resolve().parents[2]
SEEDS = REPO_ROOT / "examples" / "workspace-seeds"
SCRIPT = REPO_ROOT / ".github" / "scripts" / "read-seed-groups.sh"


def _groups(choice: SeedChoice | None) -> set[str]:
    return {f.repo_path.split("/")[1] for f in list_seed_files(SEEDS, choice=choice)}


@pytest.mark.parametrize("raw", ["", "all", " all\n"])
def test_all_is_the_default_and_changes_nothing(raw: str) -> None:
    choice = parse_seed_choice(raw)
    assert not choice.is_none
    assert list_seed_files(SEEDS, choice=choice) == list_seed_files(SEEDS)


@pytest.mark.parametrize("raw", ["none", "unreadable", ","])
def test_nothing_is_seeded_and_the_log_says_why(raw: str) -> None:
    choice = parse_seed_choice(raw)
    assert choice.is_none
    assert choice.skip_detail
    assert _groups(choice) == set()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("all", False),
        ("kestra", False),
        ("marimo", True),
        ("none", True),
        # Nobody decided anything: Kestra must not delete flows on this.
        ("unreadable", False),
    ],
)
def test_only_a_saved_choice_opts_out(raw: str, expected: bool) -> None:
    assert parse_seed_choice(raw).opted_out_of("kestra") is expected


def test_a_selection_seeds_only_its_folders() -> None:
    assert _groups(parse_seed_choice("kestra,prefect")) == {"kestra", "prefect"}


def test_an_unknown_folder_is_reported(capsys: pytest.CaptureFixture[str]) -> None:
    assert _groups(parse_seed_choice("marimo,gone")) == {"marimo"}
    assert "'gone'" in capsys.readouterr().err


def test_every_example_folder_has_a_name_the_setting_can_hold() -> None:
    """The page offers each folder; the API and the script accept only these."""
    for entry in SEEDS.iterdir():
        assert entry.is_dir(), f"{entry.name}: a file outside a folder cannot be chosen"
        assert re.fullmatch(r"[a-z0-9_-]{1,63}", entry.name)
        assert entry.name not in {"all", "none", "unreadable"}


def _read(tmp_path: Path, output: str, fail_times: int = 0) -> tuple[int, str, int]:
    """Run the script against a fake npx: exit status, stdout, calls made."""
    calls = tmp_path / "calls"
    fake = tmp_path / "bin" / "npx"
    fake.parent.mkdir()
    fake.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> "{calls}"\n'
        f'[ "$(wc -l < "{calls}")" -gt {fail_times} ] || exit 1\n'
        'printf "%s" "$FAKE_OUTPUT"\n'
    )
    fake.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{fake.parent}:{os.environ['PATH']}",
        "FAKE_OUTPUT": output,
        "SEED_GROUPS_RETRY_DELAY": "0",
    }
    done = subprocess.run(
        ["bash", str(SCRIPT), "nexus-example-com-db"], env=env, capture_output=True, text=True
    )
    lines = calls.read_text().splitlines()
    assert all("d1 execute nexus-example-com-db --remote" in line for line in lines)
    return done.returncode, done.stdout, len(lines)


def _d1(*values: str) -> str:
    return json.dumps([{"results": [{"value": v} for v in values], "success": True}])


@pytest.mark.parametrize("value", ["all", "none", "kestra,marimo"])
def test_the_script_prints_the_stored_value(tmp_path: Path, value: str) -> None:
    assert _read(tmp_path, _d1(value)) == (0, f"{value}\n", 1)


def test_a_setting_never_saved_is_all(tmp_path: Path) -> None:
    assert _read(tmp_path, _d1()) == (0, "all\n", 1)


def test_one_failed_read_is_repeated(tmp_path: Path) -> None:
    assert _read(tmp_path, _d1("none"), fail_times=1) == (0, "none\n", 2)


@pytest.mark.parametrize("output", ["", "not json", "[]", '[{"success": false}]'])
def test_an_unusable_answer_is_a_failure_and_not_all(tmp_path: Path, output: str) -> None:
    assert _read(tmp_path, output) == (1, "", 3)


def test_a_failing_wrangler_is_a_failure(tmp_path: Path) -> None:
    assert _read(tmp_path, _d1("all"), fail_times=9) == (1, "", 3)


def test_a_value_that_would_break_the_step_output_is_refused(tmp_path: Path) -> None:
    status, out, _ = _read(tmp_path, _d1("all\nother=1"))
    assert (status, out) == (1, "")


def _spin_up_steps() -> list[dict[str, object]]:
    data = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "spin-up.yml").read_text())
    return next(
        job["steps"]
        for job in data["jobs"].values()
        if any(s.get("id") == "seed-groups" for s in job.get("steps", []))
    )


def test_the_spin_up_hands_the_choice_to_the_deploy() -> None:
    steps = _spin_up_steps()
    read = next(i for i, s in enumerate(steps) if s.get("id") == "seed-groups")
    deploy = next(i for i, s in enumerate(steps) if s.get("name") == "Deploy stacks")
    assert read < deploy
    env = steps[deploy]["env"]
    assert isinstance(env, dict)
    assert env[SEED_GROUPS_ENV] == "${{ steps.seed-groups.outputs.groups }}"


@pytest.mark.parametrize(
    ("printed", "status", "expected"),
    [("kestra", 0, "kestra"), ("marimo,prefect", 0, "marimo,prefect"), ("all", 1, "unreadable")],
)
def test_the_step_passes_on_what_the_script_prints_unless_it_fails(
    tmp_path: Path, printed: str, status: int, expected: str
) -> None:
    script = tmp_path / ".github" / "scripts" / "read-seed-groups.sh"
    script.parent.mkdir(parents=True)
    script.write_text(f'[ "$1" = nexus-a-b-ch-db ] && echo {printed}\nexit {status}\n')
    step = next(s for s in _spin_up_steps() if s.get("id") == "seed-groups")
    output = tmp_path / "out"
    done = subprocess.run(
        ["bash", "-e", "-c", str(step["run"])],
        cwd=tmp_path,
        env={**os.environ, "DOMAIN": "a.b.ch", "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert output.read_text() == f"groups={expected}\n"
    assert ("::warning::" in done.stdout) == (status == 1)
