"""The spin-up refreshes the Control Plane's TEMPLATE_VERSION secret (#954).

Only setup-control-plane.yaml used to set it, so a Conductor upgrade
followed by spin-ups kept showing the version of the last deploy. These
tests run the real block from spin-up.yml against a fake `npx` that
records what wrangler was asked to do.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SPIN_UP = REPO_ROOT / ".github" / "workflows" / "spin-up.yml"
SCRIPT = REPO_ROOT / ".github" / "scripts" / "template-version.sh"


def _block() -> str:
    text = SPIN_UP.read_text()
    match = re.search(
        r'^( +)TEMPLATE_VERSION=\$\(bash [^\n]*\n.*?(?=^\1echo "✅ Credentials stored")',
        text,
        re.M | re.S,
    )
    assert match, "TEMPLATE_VERSION block not found in spin-up.yml"
    indent = match.group(1)
    return "\n".join(ln.removeprefix(indent) for ln in match.group(0).splitlines())


def _run(
    tmp_path: Path,
    *,
    version_file: str | None,
    manifest: str | None = None,
    delete_says: str = "",
) -> tuple[str, str]:
    scripts = tmp_path / ".github" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(SCRIPT, scripts)
    log = tmp_path / "npx.log"
    fake = tmp_path / "bin" / "npx"
    fake.parent.mkdir()
    # Records argv and stdin. `secret delete` fails with the given text
    # unless it is empty, which stands for a successful delete.
    fake.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$* | $(cat)" >> {log}\n'
        'if [ "$3 $4" = "secret delete" ] && [ -n "$DELETE_SAYS" ]; then\n'
        '  echo "$DELETE_SAYS"; exit 1\n'
        "fi\n"
    )
    fake.chmod(0o755)
    if version_file is not None:
        (tmp_path / ".template-version").write_text(version_file)
    if manifest is not None:
        (tmp_path / ".release-please-manifest.json").write_text(manifest)
    env = {
        **os.environ,
        "PATH": f"{fake.parent}:{os.environ['PATH']}",
        "PAGES_PROJECT": "proj",
        "DELETE_SAYS": delete_says,
    }
    result = subprocess.run(
        ["bash", "-c", _block()], cwd=tmp_path, env=env, capture_output=True, text=True, check=True
    )
    return result.stdout, log.read_text() if log.exists() else ""


def test_sets_the_version_from_the_file(tmp_path: Path) -> None:
    out, calls = _run(tmp_path, version_file=" v0.88.1\n")
    assert (
        "wrangler@4.129.0 pages secret put TEMPLATE_VERSION --project-name proj | v0.88.1" in calls
    )
    assert "✅ TEMPLATE_VERSION stored (v0.88.1)" in out


@pytest.mark.parametrize("version_file", [None, "\n"])
def test_falls_back_to_the_release_manifest(tmp_path: Path, version_file: str | None) -> None:
    """A stack nobody manages from outside has no `.template-version` (#891)."""
    out, calls = _run(tmp_path, version_file=version_file, manifest='{\n  ".": "0.93.2"\n}\n')
    assert "✅ TEMPLATE_VERSION stored (v0.93.2)" in out
    assert "pages secret put TEMPLATE_VERSION --project-name proj | v0.93.2" in calls


def test_the_file_wins_over_the_manifest(tmp_path: Path) -> None:
    out, calls = _run(tmp_path, version_file="v0.88.1", manifest='{".": "0.93.2"}')
    assert "✅ TEMPLATE_VERSION stored (v0.88.1)" in out
    assert "pages secret put TEMPLATE_VERSION --project-name proj | v0.88.1" in calls


@pytest.mark.parametrize("manifest", ["{}", '{".": ""}', "not json"])
def test_an_unusable_manifest_counts_as_no_version(tmp_path: Path, manifest: str) -> None:
    out, calls = _run(tmp_path, version_file=None, manifest=manifest)
    assert "Removed stale TEMPLATE_VERSION secret" in out
    assert "pages secret delete TEMPLATE_VERSION --project-name proj" in calls
    assert "secret put" not in calls


def test_this_repository_has_a_version() -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT)], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    )
    assert re.fullmatch(r"v\d+\.\d+\.\d+", result.stdout)


def test_both_workflows_use_the_script() -> None:
    for name in ("spin-up.yml", "setup-control-plane.yaml"):
        text = (SPIN_UP.parent / name).read_text()
        assert "TEMPLATE_VERSION=$(bash .github/scripts/template-version.sh)" in text


def test_removes_a_stale_secret_when_there_is_no_file(tmp_path: Path) -> None:
    out, calls = _run(tmp_path, version_file=None)
    assert "pages secret delete TEMPLATE_VERSION --project-name proj" in calls
    assert "Removed stale TEMPLATE_VERSION secret" in out


@pytest.mark.parametrize(
    ("says", "expected"),
    [
        ("✘ [ERROR] Secret not found", "nothing to refresh"),
        ("✘ [ERROR] Authentication error", "Could not remove"),
    ],
)
def test_a_failed_delete_is_reported_by_what_wrangler_said(
    tmp_path: Path, says: str, expected: str
) -> None:
    out, _ = _run(tmp_path, version_file=None, delete_says=says)
    assert expected in out


def test_runs_before_the_control_plane_is_redeployed() -> None:
    """The secret only reaches the running Functions with the next deploy."""
    text = SPIN_UP.read_text()
    assert text.index("TEMPLATE_VERSION=$(bash") < text.index(
        "- name: Redeploy Control Plane to activate secrets"
    )
