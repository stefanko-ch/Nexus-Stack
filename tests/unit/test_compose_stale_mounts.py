"""A container that still reads an old copy of a mounted file is recreated (#811).

The rendered compose-up script runs for real against a stand-in `docker` on
PATH and a stand-in /proc, in which each test lays out what the container
sees. What the script does about it is read from the recorded docker calls.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from nexus_deploy import compose_runner


def _bash_version() -> tuple[int, int]:
    out = subprocess.run(
        ["bash", "-c", "echo ${BASH_VERSINFO[0]} ${BASH_VERSINFO[1]}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return int(out[0]), int(out[1])


# As in test_compose_init_containers.py: the script expands possibly empty
# arrays under `set -u`, which bash only allows from 4.4 on.
pytestmark = pytest.mark.skipif(
    _bash_version() < (4, 4), reason="needs bash 4.4+, as the server has"
)

# `docker` stand-in, driven by the JSON file $FAKE_DOCKER_STATE. Every call is
# appended to $FAKE_DOCKER_CALLS.
_FAKE_DOCKER = r"""#!/usr/bin/env python3
import json, os, sys
state = json.load(open(os.environ["FAKE_DOCKER_STATE"]))
args = sys.argv[1:]
with open(os.environ["FAKE_DOCKER_CALLS"], "a") as calls:
    calls.write(" ".join(args) + "\n")
containers = state["containers"]
if args[:1] == ["compose"]:
    if "up" in args:
        if "--force-recreate" in args:
            sys.exit(state.get("recreate_rc", 0))
        sys.exit(0 if "--build" in args else state.get("second_up_rc", 0))
    if "ps" in args:
        if state.get("ps_fails"):
            sys.exit(1)
        print("\n".join(containers))
    elif "config" in args:
        print("grafana")
elif args[:1] == ["ps"]:
    print("grafana")
elif args[:1] == ["inspect"]:
    c = containers[args[-1]]
    if c.get("gone"):
        sys.exit(1)
    if ".Mounts" in args[2]:
        print("".join(f"{src}|{dest}\n" for src, dest in c["mounts"]))
    elif ".Config.Labels" in args[2]:
        print(c["pid"], c["service"])
    elif ".State.Status" in args[2] and ".Name" not in args[2]:
        # One state per look, the last one for good.
        looks = open(os.environ["FAKE_DOCKER_CALLS"]).read().count(" ".join(args) + "\n")
        state = c["states"][min(looks, len(c["states"])) - 1]
        if state == "(inspect fails)":
            sys.exit(1)
        print(state)
    else:
        print(c.get("pid_later", c["pid"]))
"""


class Server:
    """A server with one deployed stack, `grafana`, and its containers."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.stacks = tmp_path / "stacks"
        self.stack = self.stacks / "grafana"
        self.stack.mkdir(parents=True)
        (self.stack / "docker-compose.yml").write_text("services: {}\n")
        self.state: dict[str, Any] = {"containers": {}}

    def container(
        self, service: str, pid: int, mounts: list[tuple[Path, str]], **extra: Any
    ) -> None:
        self.state["containers"][f"id-{service}"] = {
            "service": service,
            "pid": pid,
            "mounts": [(str(src), dest) for src, dest in mounts],
            **extra,
        }

    def sees(self, pid: int, dest: str, content: str) -> None:
        path = self.tmp / "proc" / str(pid) / "root" / dest.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def host_file(self, name: str, content: str) -> Path:
        path = self.stack / name
        path.write_text(content)
        return path

    def deploy(self, init_wait_s: int = 30) -> tuple[str, list[str]]:
        """Run the script; return its output and the forced recreations."""
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "docker"
        fake.write_text(_FAKE_DOCKER)
        fake.chmod(0o755)
        state_file = self.tmp / "state.json"
        state_file.write_text(json.dumps(self.state))
        calls = self.tmp / "calls"
        script = compose_runner.render_remote_script(
            parents=[],
            leaves=["grafana"],
            stacks_dir=str(self.stacks),
            global_env=str(self.stacks / ".env"),
            proc_dir=str(self.tmp / "proc"),
            init_wait_s=init_wait_s,
            init_poll_s=0,
        )
        done = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            # Without pytest-cov's variables, as in test_compose_init_containers.py.
            env={
                **{
                    k: v
                    for k, v in os.environ.items()
                    if not k.startswith(("COV_CORE_", "COVERAGE_"))
                },
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "FAKE_DOCKER_STATE": str(state_file),
                "FAKE_DOCKER_CALLS": str(calls),
            },
        )
        assert done.returncode == 0, done.stderr
        recreated = [c for c in calls.read_text().splitlines() if "--force-recreate" in c]
        return done.stdout + done.stderr, recreated


@pytest.fixture
def server(tmp_path: Path) -> Server:
    return Server(tmp_path)


def test_only_the_container_with_the_old_file_is_recreated(server: Server) -> None:
    prometheus = server.host_file("prometheus.yml", "new\n")
    loki = server.host_file("loki-config.yml", "same\n")
    server.container("prometheus", 11, [(prometheus, "/etc/prometheus/prometheus.yml")])
    server.container("loki", 12, [(loki, "/etc/loki/config.yml")])
    server.sees(11, "/etc/prometheus/prometheus.yml", "old\n")
    server.sees(12, "/etc/loki/config.yml", "same\n")

    out, recreated = server.deploy()

    assert recreated == ["compose up -d --force-recreate --no-deps prometheus"]
    assert "grafana: prometheus.yml changed, recreating prometheus" in out
    assert "RESULT started=1 failed=0" in out


def test_the_stack_is_brought_up_again_after_a_recreation(server: Server) -> None:
    """So that a setup container runs against the new container, not the old."""
    conf = server.host_file("embedEtcd.yaml", "new\n")
    server.container("milvus", 11, [(conf, "/e.yaml")])
    server.sees(11, "/e.yaml", "old\n")

    server.deploy()

    ups = [c for c in (server.tmp / "calls").read_text().splitlines() if " up " in c]
    assert ups == [
        "compose up -d --build",
        "compose up -d --force-recreate --no-deps milvus",
        "compose up -d",
    ]


def test_a_failure_to_bring_the_stack_up_again_fails_it(server: Server) -> None:
    conf = server.host_file("embedEtcd.yaml", "new\n")
    server.container("milvus", 11, [(conf, "/e.yaml")])
    server.sees(11, "/e.yaml", "old\n")
    server.state["second_up_rc"] = 5

    out, _ = server.deploy()

    assert "grafana compose up failed (rc=5)" in out


def test_two_old_files_recreate_their_container_once(server: Server) -> None:
    a = server.host_file("a.conf", "new\n")
    b = server.host_file("b.conf", "new\n")
    server.container("proxy", 11, [(a, "/a"), (b, "/b")])
    server.sees(11, "/a", "old\n")
    server.sees(11, "/b", "old\n")

    _, recreated = server.deploy()

    assert recreated == ["compose up -d --force-recreate --no-deps proxy"]


def test_unchanged_files_recreate_nothing(server: Server) -> None:
    """The sync replaces every file on every deploy. Only content counts."""
    conf = server.host_file("prometheus.yml", "same\n")
    server.container("prometheus", 11, [(conf, "/etc/prometheus/prometheus.yml")])
    server.sees(11, "/etc/prometheus/prometheus.yml", "same\n")

    out, recreated = server.deploy()

    assert recreated == []
    assert "⚠" not in out


def test_what_is_not_a_deployed_file_is_not_compared(server: Server) -> None:
    """Directories, paths outside the stack's folder, exited containers."""
    (server.stack / "provisioning").mkdir()
    outside = server.tmp / "data.db"
    outside.write_text("host\n")
    server.container(
        "grafana",
        11,
        [(server.stack / "provisioning", "/etc/grafana/provisioning"), (outside, "/data.db")],
    )
    server.sees(11, "/data.db", "container\n")
    conf = server.host_file("init.sh", "new\n")
    server.container("grafana-setup", 0, [(conf, "/init.sh")])

    out, recreated = server.deploy()

    assert recreated == []
    assert "⚠" not in out


def test_the_firewall_override_survives_the_recreation(server: Server) -> None:
    (server.stack / "docker-compose.firewall.yml").write_text("services: {}\n")
    conf = server.host_file("prometheus.yml", "new\n")
    server.container("prometheus", 11, [(conf, "/p.yml")])
    server.sees(11, "/p.yml", "old\n")

    _, recreated = server.deploy()

    assert recreated == [
        "compose -f docker-compose.yml -f docker-compose.firewall.yml"
        " up -d --force-recreate --no-deps prometheus"
    ]


def test_a_failed_recreation_fails_the_stack(server: Server) -> None:
    conf = server.host_file("prometheus.yml", "new\n")
    server.container("prometheus", 11, [(conf, "/p.yml")])
    server.sees(11, "/p.yml", "old\n")
    server.state["recreate_rc"] = 7

    out, _ = server.deploy()

    assert "grafana compose up failed (rc=7)" in out
    assert "RESULT started=0 failed=1" in out


def test_a_stack_that_cannot_be_checked_fails(server: Server) -> None:
    server.state["ps_fails"] = True

    out, _ = server.deploy()

    assert "could not list its containers" in out
    assert "RESULT started=0 failed=1" in out


def test_a_file_that_cannot_be_compared_fails_the_stack(server: Server) -> None:
    conf = server.host_file("prometheus.yml", "new\n")
    server.container("prometheus", 11, [(conf, "/missing.yml")])

    out, recreated = server.deploy()

    assert recreated == []
    assert "could not compare /missing.yml in prometheus" in out
    assert "RESULT started=0 failed=1" in out


def test_a_container_that_restarted_meanwhile_is_no_failure(server: Server) -> None:
    conf = server.host_file("prometheus.yml", "new\n")
    server.container("prometheus", 11, [(conf, "/p.yml")], pid_later=12)

    out, recreated = server.deploy()

    assert recreated == []
    assert "RESULT started=1 failed=0" in out


def test_a_container_that_cannot_be_inspected_fails_the_stack(server: Server) -> None:
    server.container("loki", 12, [], gone=True)

    out, _ = server.deploy()

    assert "could not inspect container id-loki" in out
    assert "RESULT started=0 failed=1" in out


def test_a_mounted_file_missing_on_the_server_fails_the_stack(server: Server) -> None:
    server.container("prometheus", 11, [(server.stack / "gone.yml", "/p.yml")])
    server.sees(11, "/p.yml", "old\n")

    out, recreated = server.deploy()

    assert recreated == []
    assert "gone.yml is mounted into prometheus but missing on the server" in out
    assert "RESULT started=0 failed=1" in out


def test_a_running_init_container_is_not_interrupted(server: Server) -> None:
    script = server.host_file("init.sh", "new\n")
    server.container("openbao-init", 11, [(script, "/init.sh")])
    server.sees(11, "/init.sh", "old\n")

    out, recreated = server.deploy()

    assert recreated == []
    assert "openbao-init is still running and is left alone" in out


def _stale_server_with_a_running_init(
    server: Server, states: list[str], init_pid: int = 12
) -> None:
    conf = server.host_file("bao.hcl", "new\n")
    server.container("openbao", 11, [(conf, "/bao.hcl")])
    server.sees(11, "/bao.hcl", "old\n")
    server.container("openbao-init", init_pid, [], states=states)


def test_a_server_is_not_replaced_under_a_running_init(server: Server) -> None:
    _stale_server_with_a_running_init(server, ["running", "restarting", "running", "exited"])

    out, recreated = server.deploy()

    assert recreated == ["compose up -d --force-recreate --no-deps openbao"], out
    calls = (server.tmp / "calls").read_text().splitlines()
    looks = [i for i, c in enumerate(calls) if c == "inspect -f {{.State.Status}} id-openbao-init"]
    assert len(looks) == 4
    assert looks[-1] < calls.index(recreated[0])


def test_an_init_between_two_attempts_is_waited_for(server: Server) -> None:
    """It has no process then, so its PID is 0."""
    _stale_server_with_a_running_init(server, ["restarting"], init_pid=0)

    out, recreated = server.deploy(init_wait_s=1)

    assert recreated == []
    assert "still restarting after 1s, so nothing was recreated" in out


def test_an_init_that_cannot_be_inspected_fails_the_stack(server: Server) -> None:
    _stale_server_with_a_running_init(server, ["running", "(inspect fails)"])

    out, recreated = server.deploy()

    assert recreated == []
    assert "could not inspect setup container id-openbao-init" in out
    assert "RESULT started=0 failed=1" in out


def test_an_init_that_never_ends_fails_the_stack(server: Server) -> None:
    _stale_server_with_a_running_init(server, ["running"])

    out, recreated = server.deploy(init_wait_s=1)

    assert recreated == []
    assert "still running after 1s, so nothing was recreated" in out
    assert "RESULT started=0 failed=1" in out


def test_every_mount_is_checked_before_anything_is_recreated(server: Server) -> None:
    conf = server.host_file("a.conf", "new\n")
    server.container("proxy", 11, [(conf, "/a"), (server.stack / "gone.conf", "/b")])
    server.sees(11, "/a", "old\n")

    out, recreated = server.deploy()

    assert recreated == []
    assert "gone.conf is mounted into proxy but missing on the server" in out
    assert "RESULT started=0 failed=1" in out


def test_a_restart_during_the_check_does_not_end_it(server: Server) -> None:
    conf = server.host_file("a.conf", "new\n")
    mounts = [(conf, "/a"), (conf, "/unreadable"), (server.stack / "gone.conf", "/b")]
    server.container("proxy", 11, mounts, pid_later=12)
    server.sees(11, "/a", "old\n")

    out, recreated = server.deploy()

    assert recreated == []
    assert "gone.conf is mounted into proxy but missing on the server" in out


@pytest.mark.parametrize("target", ["/opt/druid-37", "druid-37", "../opt/./druid-37"])
def test_symlinks_are_followed_inside_the_container(server: Server, target: str) -> None:
    conf = server.host_file("log4j2.xml", "new\n")
    server.container("broker", 11, [(conf, "/opt/druid/conf/log4j2.xml")])
    server.sees(11, "/opt/druid-37/conf/log4j2.xml", "old\n")
    (server.tmp / "proc/11/root/opt/druid").symlink_to(target)

    out, recreated = server.deploy()

    assert recreated == ["compose up -d --force-recreate --no-deps broker"], out


def test_a_symlink_loop_ends(server: Server) -> None:
    conf = server.host_file("a.conf", "new\n")
    server.container("proxy", 11, [(conf, "/loop/a.conf")])
    root = server.tmp / "proc/11/root"
    root.mkdir(parents=True)
    (root / "loop").symlink_to("/loop")

    out, _ = server.deploy()

    assert "could not compare /loop/a.conf in proxy" in out
