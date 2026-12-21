"""Which old snapshots a teardown deletes from the R2 bucket.

The part of the snapshot script that moves ``latest.txt`` and deletes old
snapshots runs here in a real bash, against an ``rclone`` that works on a
local directory. The bucket holds the only copy of a torn-down stack's
data, so most cases are about what must still be there afterwards.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from nexus_deploy.s3_persistence import (
    SNAPSHOTS_TO_KEEP,
    S3Endpoint,
    S3PersistenceError,
    render_snapshot_script,
)

NEW = "20261221T120000Z"
OLD = [f"202612{day:02d}T120000Z" for day in range(10, 16)]  # oldest first

# `$FAIL` holds a pattern; a call whose arguments match it fails.
_RCLONE = r"""#!/usr/bin/env bash
echo "$*" >> "$CALLS"
if [ -n "${FAIL:-}" ] && [[ "$*" == $FAIL ]]; then echo "rclone: simulated failure" >&2; exit 1; fi
cmd=$1; shift
dirs_only=0; paths=()
while [ $# -gt 0 ]; do
  case "$1" in
    --dirs-only) dirs_only=1 ;;
    --checkers) shift ;;
    *) paths+=("${1/#r2:nexus-test/$STORE}") ;;
  esac
  shift
done
case "$cmd" in
  lsf) for e in "${paths[0]%/}"/*; do
         if [ -d "$e" ]; then echo "$(basename "$e")/"
         elif [ -f "$e" ] && [ "$dirs_only" -eq 0 ]; then basename "$e"; fi
       done ;;
  cat) cat "${paths[0]}" ;;
  copyto) cp "${paths[0]}" "${paths[1]}" ;;
  delete) rm -r "${paths[0]}" ;;
  *) echo "unexpected rclone $cmd" >&2; exit 64 ;;
esac
"""


def _script(timestamp: str = NEW) -> str:
    return render_snapshot_script(
        endpoint=S3Endpoint(
            endpoint="https://example.r2.cloudflarestorage.com",
            region="auto",
            access_key="k",
            secret_key="s",
            bucket="nexus-test",
        ),
        stack_slug="nexus-test",
        template_version="v0.0.0",
        timestamp=timestamp,
        postgres_targets=(),
        rsync_targets=(),
    )


class Bucket:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.snapshots = root / "store" / "snapshots"
        self.snapshots.mkdir(parents=True)
        (root / "bin").mkdir()
        (root / "work").mkdir()
        rclone = root / "bin" / "rclone"
        rclone.write_text(_RCLONE)
        rclone.chmod(0o755)

    def add(self, *names: str) -> None:
        for name in names:
            (self.snapshots / name).mkdir()
            (self.snapshots / name / "manifest.json").write_text("{}")

    def point_latest_at(self, value: str) -> None:
        (self.snapshots / "latest.txt").write_text(value)

    def names(self) -> list[str]:
        return sorted(p.name for p in self.snapshots.iterdir() if p.is_dir())

    def finish_snapshot(self, fail: str = "", script: str = "") -> subprocess.CompletedProcess[str]:
        """Run the script from just after the verification to its end."""
        script = script or _script()
        tail = script[script.index('PREVIOUS=""\n') :]
        head = (
            "set -euo pipefail\n"
            f"TIMESTAMP={NEW}\nBUCKET=r2:nexus-test\nSNAPSHOT_PREFIX=snapshots/{NEW}\n"
            f"WORKDIR={shlex.quote(str(self.root / 'work'))}\n"
        )
        return subprocess.run(
            ["bash", "-c", head + tail],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
            env={
                **os.environ,
                "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
                "STORE": str(self.root / "store"),
                "CALLS": str(self.root / "calls"),
                "FAIL": fail,
            },
        )

    def assert_new_is_latest(self) -> None:
        assert (self.snapshots / "latest.txt").read_text().strip() == NEW
        assert NEW in self.names()


@pytest.fixture
def bucket(tmp_path: Path) -> Bucket:
    b = Bucket(tmp_path)
    b.add(NEW)  # uploaded and verified before the part under test
    return b


def test_keeps_three() -> None:
    """The number is a decision about how far back a stack can go."""
    assert SNAPSHOTS_TO_KEEP == 3


def test_deletes_all_but_the_newest(bucket: Bucket) -> None:
    bucket.add(*OLD)
    bucket.point_latest_at(OLD[-1] + "\n")
    result = bucket.finish_snapshot()
    assert result.returncode == 0, result.stderr
    assert bucket.names() == [*OLD[-2:], NEW]
    assert "old snapshots deleted: 4" in result.stdout
    assert "::warning" not in result.stdout
    bucket.assert_new_is_latest()


@pytest.mark.parametrize("existing", [0, 1, 2])
def test_deletes_nothing_up_to_the_limit(bucket: Bucket, existing: int) -> None:
    kept = OLD[len(OLD) - existing :]
    bucket.add(*kept)
    if kept:
        bucket.point_latest_at(kept[-1])
    result = bucket.finish_snapshot()
    assert result.returncode == 0, result.stderr
    assert bucket.names() == [*kept, NEW]
    assert "::warning" not in result.stdout
    bucket.assert_new_is_latest()


def test_failed_attempts_do_not_push_out_the_last_verified_snapshot(bucket: Bucket) -> None:
    """Every directory newer than the one `latest` names is an attempt that
    was never verified."""
    bucket.add(*OLD)
    bucket.point_latest_at(OLD[1])
    result = bucket.finish_snapshot()
    assert result.returncode == 0, result.stderr
    assert bucket.names() == [OLD[1], *OLD[-2:], NEW]


def test_deletes_nothing_when_there_was_no_pointer(bucket: Bucket) -> None:
    """The newest directories may all be failed attempts, and nothing says
    which of the others was verified."""
    bucket.add(*OLD)
    result = bucket.finish_snapshot()
    assert result.returncode == 0, result.stderr
    assert bucket.names() == [*OLD, NEW]
    assert "deleting nothing" in result.stderr
    assert "::warning" in result.stdout
    bucket.assert_new_is_latest()


def test_the_next_teardown_deletes_what_a_missing_pointer_kept(bucket: Bucket) -> None:
    bucket.add(*OLD)
    bucket.finish_snapshot()
    result = bucket.finish_snapshot()
    assert result.returncode == 0, result.stderr
    assert bucket.names() == [*OLD[-2:], NEW]


@pytest.mark.parametrize("timestamp", ["backup1", "20261221", "20261221T120000Z\n"])
def test_rejects_a_timestamp_the_deletion_would_not_recognise(timestamp: str) -> None:
    with pytest.raises(S3PersistenceError, match="timestamp"):
        _script(timestamp)


def test_leaves_directories_it_does_not_know(bucket: Bucket) -> None:
    foreign = ["20250101", "20250101T000000Z-copy", "before-exam"]
    bucket.add(*OLD, *foreign)
    bucket.point_latest_at(OLD[-1])
    result = bucket.finish_snapshot()
    assert result.returncode == 0, result.stderr
    assert set(foreign) <= set(bucket.names())
    assert OLD[0] not in bucket.names()


@pytest.mark.parametrize(
    ("latest", "fail"),
    [
        (OLD[-1], "lsf r2:nexus-test/snapshots/"),
        (OLD[-1], "cat *"),
        (OLD[-1], "lsf --dirs-only *"),
        ("", ""),
        ("not a timestamp", ""),
    ],
    ids=["first-listing", "pointer", "second-listing", "empty-pointer", "broken-pointer"],
)
def test_deletes_nothing_when_unsure(bucket: Bucket, latest: str, fail: str) -> None:
    """The snapshot still counts, so the teardown goes on, with a warning."""
    bucket.add(*OLD)
    bucket.point_latest_at(latest)
    result = bucket.finish_snapshot(fail)
    assert result.returncode == 0, result.stderr
    assert bucket.names() == [*OLD, NEW]
    assert "deleting nothing" in result.stderr
    assert "::warning title=Old R2 snapshots not deleted::" in result.stdout
    bucket.assert_new_is_latest()


def test_deletes_nothing_from_a_listing_without_the_new_snapshot(bucket: Bucket) -> None:
    bucket.add(*OLD)
    bucket.point_latest_at(OLD[-1])
    (bucket.snapshots / NEW / "manifest.json").unlink()
    (bucket.snapshots / NEW).rmdir()
    result = bucket.finish_snapshot()
    assert result.returncode == 0, result.stderr
    assert bucket.names() == OLD
    assert "::warning" in result.stdout


def test_a_failed_deletion_warns_and_does_not_fail_the_teardown(bucket: Bucket) -> None:
    bucket.add(*OLD)
    bucket.point_latest_at(OLD[-1])
    result = bucket.finish_snapshot(f"delete *{OLD[1]}")
    assert result.returncode == 0, result.stderr
    # Oldest first, and it stops at the failure.
    assert bucket.names() == [*OLD[1:], NEW]
    assert f"could not delete all of {OLD[1]}" in result.stderr
    assert "::warning" in result.stdout
    assert "old snapshots deleted" not in result.stdout


def test_stops_when_the_time_budget_is_used_up(bucket: Bucket) -> None:
    bucket.add(*OLD)
    bucket.point_latest_at(OLD[-1])
    script = _script()
    assert "SECONDS + 600" in script
    result = bucket.finish_snapshot(script=script.replace("SECONDS + 600", "SECONDS + 0"))
    assert result.returncode == 0, result.stderr
    assert bucket.names() == [*OLD, NEW]
    assert "out of time" in result.stderr
    assert "::warning" in result.stdout


def test_a_pointer_that_cannot_be_moved_fails_before_any_deletion(bucket: Bucket) -> None:
    bucket.add(*OLD)
    bucket.point_latest_at(OLD[-1])
    result = bucket.finish_snapshot("copyto *")
    assert result.returncode != 0
    assert bucket.names() == [*OLD, NEW]
    assert "delete " not in (bucket.root / "calls").read_text()


def test_deletion_comes_after_verification_and_pointer() -> None:
    script = _script()
    verified = script.index('if [ "$verify_failed" -ne 0 ]')
    moved = script.index('rclone copyto "$WORKDIR/latest.txt"')
    assert verified < moved < script.index("rclone delete")
    assert script.count("rclone delete") == 1
    assert "rclone purge" not in script
