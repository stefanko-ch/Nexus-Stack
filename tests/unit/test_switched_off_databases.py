"""A stack that is switched off keeps its saved database (#931).

Both scripts run here in a real bash, with a ``docker`` whose containers are
files and an ``rclone`` that works on a local directory: the cleanup that
removes a switched-off stack, and the whole snapshot of a teardown.
"""

from __future__ import annotations

import gzip
import os
import subprocess
from pathlib import Path

import pytest

from nexus_deploy.s3_persistence import (
    SWITCHED_OFF_DUMPS_DIR,
    PostgresDumpTarget,
    S3Endpoint,
    render_snapshot_script,
)
from nexus_deploy.s3_restore import standard_targets
from nexus_deploy.stack_sync import cleanup_disabled_stacks, render_cleanup_script

OLD = "20261220T120000Z"
NEW = "20261221T120000Z"
WIKI = PostgresDumpTarget(container="wiki-db", database="wiki", user="nexus-wiki")
GIT = PostgresDumpTarget(container="git-db", database="git", user="nexus-git")

# A container is the file $CONTAINERS/<name>: running state, project directory.
_DOCKER = r"""#!/usr/bin/env bash
echo "$*" >> "$CALLS"
if [ "$1" = "${DOCKER_FAILS:-}" ]; then echo "daemon error" >&2; exit 1; fi
case "$1" in
  ps) ls "$CONTAINERS" ;;
  inspect)
    f="$CONTAINERS/${!#}"
    [ -f "$f" ] || { echo "No such object" >&2; exit 1; }
    if [[ "$*" == *working_dir* ]]; then cat "$f"; else cut -d' ' -f1 "$f"; fi ;;
  exec)
    [[ "$*" == *pg_isready* ]] && exit 0
    if [ -n "${DUMP_FAILS:-}" ]; then echo part; exit 1; fi
    echo "live $2" ;;
  compose) [ "$2" = down ] && grep -l " $PWD$" "$CONTAINERS"/* | xargs rm -f ;;
esac
exit 0
"""

_RCLONE = r"""#!/usr/bin/env bash
if [ -n "${FAIL:-}" ] && [[ "$*" == $FAIL ]]; then echo "simulated failure" >&2; exit 1; fi
cmd=$1; shift; p=()
for a in "$@"; do case "$a" in -*) ;; *) p+=("${a/#cloudflare-r2:nexus-test/$STORE}") ;; esac; done
case "$cmd" in
  lsf) for e in "${p[0]%/}"/*; do
         if [ -d "$e" ]; then echo "$(basename "$e")/"; elif [ -f "$e" ]; then basename "$e"; fi
       done ;;
  cat) cat "${p[0]}" ;;
  copyto) [ -n "${COPIES_NOTHING:-}" ] && [[ "${p[0]}" == *.dump.gz ]] && exit 0
          mkdir -p "$(dirname "${p[1]}")"; cp "${p[0]}" "${p[1]}" ;;
  sync) for e in "${p[0]}"/*; do [ -e "$e" ] || continue; mkdir -p "${p[1]}"; cp "$e" "${p[1]}/"; done ;;
  check) (cd "${p[0]}" && find . -type f) | while read -r f; do
           cmp -s "${p[0]}/$f" "${p[1]}/$f" || echo "* $f"; done ;;
  delete) rm -r "${p[0]}" ;;
  *) exit 64 ;;
esac
"""


class Server:
    def __init__(self, root: Path) -> None:
        self.root = root
        for name in ("bin", "containers", "stacks", "markers", "store/snapshots"):
            (root / name).mkdir(parents=True)
        self.dumps = root / "switched-off"
        self.snapshots = root / "store" / "snapshots"
        tools = {
            "docker": _DOCKER,
            "rclone": _RCLONE,
            "flock": "#!/bin/sh\n",
            "timeout": '#!/bin/bash\nshift; "$@"\n',
        }
        for name, text in tools.items():
            (root / "bin" / name).write_text(text)
            (root / "bin" / name).chmod(0o755)

    def deploy(self, stack: str, container: str, *, running: bool = True) -> Path:
        folder = self.root / "stacks" / stack
        folder.mkdir()
        (folder / "docker-compose.yml").write_text("services: {}\n")
        state = "true" if running else "false"
        (self.root / "containers" / container).write_text(f"{state} {folder.resolve()}\n")
        (self.root / "markers" / container).touch()
        return folder

    def saved(self, stamp: str, **dumps: str) -> None:
        folder = self.snapshots / stamp
        folder.mkdir()
        (folder / "manifest.json").write_text("{}")
        for name, text in dumps.items():
            (folder / "postgres").mkdir(exist_ok=True)
            (folder / "postgres" / f"{name}.dump.gz").write_bytes(gzip.compress(text.encode()))
        (self.snapshots / "latest.txt").write_text(stamp + "\n")

    def _run(self, script: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", script],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
            env={
                **os.environ,
                "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
                "CONTAINERS": str(self.root / "containers"),
                "STORE": str(self.root / "store"),
                "CALLS": str(self.root / "calls"),
                **env,
            },
        )

    def switch_off_all_but(self, *enabled: str, **env: str) -> subprocess.CompletedProcess[str]:
        script = render_cleanup_script(
            list(enabled),
            stacks_dir=str(self.root / "stacks"),
            databases=(WIKI, GIT),
            dumps_dir=str(self.dumps),
            marker_dir=str(self.root / "markers"),
        )
        return self._run(script, **env)

    def teardown(self, **env: str) -> subprocess.CompletedProcess[str]:
        script = render_snapshot_script(
            endpoint=S3Endpoint(
                endpoint="https://example.r2.cloudflarestorage.com",
                region="auto",
                access_key="k",
                secret_key="s",
                bucket="nexus-test",
            ),
            stack_slug="nexus-test",
            template_version="v0.0.0",
            timestamp=NEW,
            postgres_targets=(WIKI, GIT),
            rsync_targets=(),
        )
        for old, new in (
            ("/run/lock/nexus-snapshot.lock", "lock"),
            ("/tmp/nexus-snapshot-logs", "logs"),  # noqa: S108
            ("/tmp/nexus-snapshot", "work"),  # noqa: S108
            (SWITCHED_OFF_DUMPS_DIR, "switched-off"),
        ):
            assert old in script
            script = script.replace(old, str(self.root / new))
        return self._run(script, **env)

    def latest_dumps(self) -> dict[str, str]:
        stamp = (self.snapshots / "latest.txt").read_text().strip()
        return {
            p.name.removesuffix(".dump.gz"): gzip.decompress(p.read_bytes()).decode().strip()
            for p in (self.snapshots / stamp / "postgres").glob("*.dump.gz")
        }


@pytest.fixture
def server(tmp_path: Path) -> Server:
    return Server(tmp_path)


def test_a_stack_that_was_never_on_keeps_its_saved_database(server: Server) -> None:
    server.deploy("git", "git-db")
    server.saved(OLD, wiki="old wiki", git="old git")
    result = server.teardown()
    assert result.returncode == 0, result.stderr
    assert (server.snapshots / "latest.txt").read_text().strip() == NEW
    assert server.latest_dumps() == {"wiki": "old wiki", "git": "live git-db"}


def test_a_stack_switched_off_later_keeps_what_was_added_since(server: Server) -> None:
    folder = server.deploy("wiki", "wiki-db")
    server.deploy("git", "git-db")
    server.saved(OLD, wiki="old wiki", git="old git")
    result = server.switch_off_all_but("git")
    assert "RESULT stopped=1 removed=1 failed=0" in result.stdout, result.stderr
    assert not folder.exists()
    assert [p.name for p in server.dumps.iterdir()] == ["wiki.dump.gz"]
    assert server.dumps.stat().st_mode & 0o777 == 0o700
    assert server.teardown().returncode == 0
    assert server.latest_dumps() == {"wiki": "live wiki-db", "git": "live git-db"}


def test_a_stack_switched_on_again_is_dumped_live(server: Server) -> None:
    server.dumps.mkdir()
    (server.dumps / "wiki.dump.gz").write_bytes(gzip.compress(b"from when it was off"))
    server.deploy("wiki", "wiki-db")
    assert server.teardown().returncode == 0
    assert server.latest_dumps() == {"wiki": "live wiki-db"}


def test_a_failed_dump_leaves_the_stack_running(server: Server) -> None:
    folder = server.deploy("wiki", "wiki-db")
    result = server.switch_off_all_but(DUMP_FAILS="1")
    assert "RESULT stopped=0 removed=0 failed=1" in result.stdout
    assert "could not back up the database of wiki" in result.stderr
    assert folder.exists()
    assert (server.root / "containers" / "wiki-db").exists()
    assert list(server.dumps.iterdir()) == []


@pytest.mark.parametrize("command", ["ps", "inspect"])
def test_a_docker_that_does_not_answer_is_not_an_absent_database(
    server: Server, command: str
) -> None:
    folder = server.deploy("wiki", "wiki-db")
    result = server.switch_off_all_but(DOCKER_FAILS=command)
    assert "RESULT stopped=0 removed=0 failed=1" in result.stdout
    assert folder.exists()


def test_a_dump_from_when_it_was_off_does_not_replace_a_newer_backup(server: Server) -> None:
    """The teardown failed after its backup, and the stack was then removed
    without a new dump, because its database was down."""
    server.dumps.mkdir()
    (server.dumps / "wiki.dump.gz").write_bytes(gzip.compress(b"from when it was off"))
    server.deploy("wiki", "wiki-db")
    assert server.teardown().returncode == 0
    (server.root / "containers" / "wiki-db").unlink()
    result = server.teardown()
    assert result.returncode == 0, result.stderr
    assert server.latest_dumps() == {"wiki": "live wiki-db"}


def test_a_database_never_restored_here_is_not_dumped(server: Server) -> None:
    """It is empty because its restore did not run; R2 holds the data."""
    server.deploy("wiki", "wiki-db")
    (server.root / "markers" / "wiki-db").unlink()
    server.saved(OLD, wiki="old wiki")
    result = server.switch_off_all_but()
    assert "RESULT stopped=1 removed=1 failed=0" in result.stdout
    assert server.teardown().returncode == 0
    assert server.latest_dumps() == {"wiki": "old wiki"}


def test_a_stopped_database_does_not_keep_the_stack_on(server: Server) -> None:
    server.deploy("wiki", "wiki-db", running=False)
    server.saved(OLD, wiki="old wiki")
    result = server.switch_off_all_but()
    assert "RESULT stopped=1 removed=1 failed=0" in result.stdout
    assert "wiki-db is not running" in result.stderr
    assert server.teardown().returncode == 0
    assert server.latest_dumps() == {"wiki": "old wiki"}


@pytest.mark.parametrize("saved", [False, True])
def test_nothing_to_keep_is_not_an_error(server: Server, saved: bool) -> None:
    """An empty bucket, and a snapshot that holds no dump at all."""
    server.deploy("git", "git-db")
    if saved:
        server.saved(OLD)
    result = server.teardown()
    assert result.returncode == 0, result.stderr
    assert server.latest_dumps() == {"git": "live git-db"}


@pytest.mark.parametrize(
    "env",
    [
        {"FAIL": "lsf */snapshots/"},
        {"FAIL": f"lsf */snapshots/{OLD}/"},
        {"FAIL": f"lsf */snapshots/{OLD}/postgres/"},
        {"FAIL": "cat *latest.txt"},
        {"FAIL": "copyto *wiki.dump.gz *"},
        {"COPIES_NOTHING": "1"},
    ],
)
def test_a_saved_database_that_cannot_be_kept_stops_the_teardown(
    server: Server, env: dict[str, str]
) -> None:
    server.saved(OLD, wiki="old wiki")
    assert server.teardown(**env).returncode != 0
    assert (server.snapshots / "latest.txt").read_text().strip() == OLD


def test_the_cleanup_covers_every_database_a_teardown_backs_up() -> None:
    scripts: list[str] = []

    def run(script: str) -> subprocess.CompletedProcess[str]:
        scripts.append(script)
        return subprocess.CompletedProcess([], 0, "RESULT stopped=0 removed=0 failed=0\n", "")

    cleanup_disabled_stacks(["git"], script_runner=run)
    for pg in standard_targets()[0]:
        assert f"dump_database {pg.container} {pg.database} {pg.user} " in scripts[0]
