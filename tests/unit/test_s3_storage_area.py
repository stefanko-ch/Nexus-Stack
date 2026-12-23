"""The release gate keeps its backups apart from the stack's own (#1049).

A server remembers in a file which directory of the bucket its data belongs
to. Restore and snapshot both read it there, so whichever teardown removes a
gate server writes to the gate's directory. The scripts run in real bash.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from nexus_deploy import s3_persistence, s3_restore
from nexus_deploy.s3_persistence import S3Endpoint, S3PersistenceError

ENDPOINT = S3Endpoint(
    endpoint="https://example.r2.cloudflarestorage.com",
    region="auto",
    access_key="k",
    secret_key="s",
    bucket="nexus-test",
)


class _LocalBash:
    def run_script(self, script: str, *, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=check, timeout=30
        )


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "nexus-data"
    monkeypatch.setattr(s3_persistence, "STORAGE_AREA_FILE", str(root / ".nexus-storage-area"))
    monkeypatch.setattr(s3_restore, "RESTORE_MARKER", str(root / ".nexus-restored"))
    return root


def _claim(area: str = "release-gate") -> None:
    ssh: Any = _LocalBash()
    s3_restore.claim_storage_area(ssh, area)


def _bucket() -> subprocess.CompletedProcess[str]:
    script = ["set -euo pipefail", "BUCKET=r2:nexus-test", *s3_persistence.storage_area_lines()]
    return _LocalBash().run_script("\n".join([*script, 'echo "$BUCKET"']), check=False)


def test_a_server_without_an_area_uses_the_top_of_the_bucket(data: Path) -> None:
    assert _bucket().stdout == "r2:nexus-test\n"


def test_a_claimed_server_uses_its_directory(data: Path) -> None:
    _claim()
    _claim()  # the same spin-up run again
    assert _bucket().stdout.splitlines()[-1] == "r2:nexus-test/release-gate"


def test_a_server_that_was_restored_as_the_users_is_not_claimed(data: Path) -> None:
    data.mkdir()
    (data / ".nexus-restored").touch()
    with pytest.raises(S3PersistenceError, match="tear the server down first"):
        _claim()
    assert _bucket().stdout == "r2:nexus-test\n"


def test_a_gate_server_can_be_claimed_again_after_its_restore(data: Path) -> None:
    _claim()
    (data / ".nexus-restored").touch()
    _claim()
    assert _bucket().stdout.splitlines()[-1] == "r2:nexus-test/release-gate"


def test_a_normal_spin_up_stops_on_a_server_the_gate_left_behind(data: Path) -> None:
    _claim()
    with pytest.raises(S3PersistenceError, match="stack's own backup; tear the server down"):
        _claim("")


@pytest.mark.parametrize("restored", [True, False])
def test_a_normal_spin_up_leaves_the_users_server_as_it_is(data: Path, restored: bool) -> None:
    data.mkdir()
    if restored:
        (data / ".nexus-restored").touch()
    _claim("")
    assert not (data / ".nexus-storage-area").exists()


def test_a_teardown_for_the_gate_claims_a_server_whose_deploy_failed_early(data: Path) -> None:
    """Such a server never recorded its area; its empty state would become
    the stack's own latest backup."""
    seen: list[str] = []

    class _Ssh(_LocalBash):
        def run_script(
            self, script: str, *, check: bool = True, detached: bool = False
        ) -> subprocess.CompletedProcess[str]:
            if not detached:
                return super().run_script(script, check=check)
            seen.append((data / ".nexus-storage-area").read_text())
            return subprocess.CompletedProcess([], 0, "", "")

    ssh: Any = _Ssh()
    env = {
        "NEXUS_S3_PERSISTENCE": "true",
        "PERSISTENCE_S3_ENDPOINT": ENDPOINT.endpoint,
        "PERSISTENCE_S3_REGION": "auto",
        "PERSISTENCE_S3_BUCKET": "nexus-test",
        "R2_ACCESS_KEY_ID": "k",
        "R2_SECRET_ACCESS_KEY": "s",
        "NEXUS_STORAGE_AREA": "release-gate",
    }
    s3_restore.snapshot_to_s3(ssh, stack_slug="nexus-test", template_version="v0", env=env)
    assert seen == ["release-gate\n"]


def test_a_server_of_another_area_is_not_claimed(data: Path) -> None:
    _claim("other")
    with pytest.raises(S3PersistenceError, match="tear the server down first"):
        _claim()
    assert _bucket().stdout.splitlines()[-1] == "r2:nexus-test/other"


@pytest.mark.parametrize("area", ["../x", "a/b", "A", "a b", "$(id)", "a\n", "-a"])
def test_a_bad_area_never_reaches_the_server(data: Path, area: str) -> None:
    with pytest.raises(S3PersistenceError, match="NEXUS_STORAGE_AREA"):
        _claim(area)
    assert not data.exists()


@pytest.mark.parametrize("content", ["", "../x", "a/b", "a b"])
def test_an_unreadable_area_stops_rather_than_using_the_users_backup(
    data: Path, content: str
) -> None:
    data.mkdir()
    (data / ".nexus-storage-area").write_text(content)
    result = _bucket()
    assert result.returncode == 1
    assert result.stdout == ""
    assert "no valid storage area" in result.stderr


def test_restore_and_snapshot_enter_the_area_before_they_use_the_bucket() -> None:
    snapshot = s3_persistence.render_snapshot_script(
        endpoint=ENDPOINT,
        stack_slug="nexus-test",
        template_version="v0.0.0",
        timestamp="20261223T060000Z",
        postgres_targets=(),
        rsync_targets=(),
    )
    restore = s3_persistence.render_restore_script(
        endpoint=ENDPOINT, postgres_targets=(), rsync_targets=(), local_root="/mnt/nexus-data"
    )
    entered = "\n".join(s3_persistence.storage_area_lines())
    for script in (snapshot, restore):
        assert script.count(entered) == 1
        before = script[: script.index(entered)]
        assert "$BUCKET" not in before
        assert before.splitlines()[-1].startswith("BUCKET=")


def test_a_new_server_records_its_area_on_its_first_boot() -> None:
    """Before any deploy step can fail: without the file, a later normal
    teardown would back the test data up as the stack's own."""
    root = Path(__file__).resolve().parents[2]
    tofu = (root / "tofu" / "stack" / "main.tf").read_text()
    assert f"echo '${{var.storage_area}}' > {s3_persistence.STORAGE_AREA_FILE}" in tofu
    assert "    set -e${local.record_storage_area}\n" in tofu
    spin_up = (root / ".github" / "workflows" / "spin-up.yml").read_text()
    assert "TF_VAR_storage_area: ${{ inputs.storage_area }}" in spin_up


def test_no_backup_contains_the_area_file() -> None:
    _, rsync = s3_restore.standard_targets()
    for target in rsync:
        assert not s3_persistence.STORAGE_AREA_FILE.startswith(target.local_path.rstrip("/") + "/")
