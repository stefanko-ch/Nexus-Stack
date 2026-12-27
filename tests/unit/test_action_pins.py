"""Code that runs with the deployment credentials is pinned (#652).

A tag such as `@v5` can be moved to other code at any time, and that code
then runs with every secret the workflow holds. A commit SHA cannot. The
version comment is what a reader, and Dependabot, go by.

What this cannot see: whether a SHA is the commit the comment names. That
takes the network and is checked when a pin is changed.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GITHUB = REPO_ROOT / ".github"
MAIN_TF = REPO_ROOT / "tofu" / "stack" / "main.tf"
INSTALL_TOOL = GITHUB / "scripts" / "install-tool.sh"

_USES = re.compile(r"^\s*(?:-\s+)?[\"']?uses[\"']?\s*:\s*(.*?)\s*$")
_PINNED = re.compile(r"([\w.-]+/[\w./-]+)@([0-9a-f]{40}) # (v\d+\.\d+\.\d+)")


def _external_uses(text: str) -> list[str]:
    """Every `uses:` value that is not a path in this repository."""
    values = [m[1] for line in text.splitlines() if (m := _USES.match(line))]
    return [v for v in values if not v.strip("\"'").startswith("./")]


def _parsed_uses(node: Any) -> list[str]:
    """The same references, read from the parsed YAML in any notation."""
    if isinstance(node, list):
        return [u for item in node for u in _parsed_uses(item)]
    if not isinstance(node, dict):
        return []
    own = [v for k, v in node.items() if k == "uses" and isinstance(v, str)]
    nested = [u for v in node.values() for u in _parsed_uses(v)]
    return [u for u in own if not u.startswith("./")] + nested


def _unseen(text: str) -> list[str]:
    """References the line search misses, such as `- {uses: a/b@v1}`.

    Only the lines carry the version comment, so a step has to be written
    in the notation the line search reads.
    """
    seen = [v.split(" #")[0].strip().strip("\"'") for v in _external_uses(text)]
    # Counted, not compared as sets: the same reference may also stand on a
    # line of its own elsewhere in the file.
    return sorted((Counter(_parsed_uses(yaml.safe_load(text))) - Counter(seen)).elements())


def _all_uses() -> list[tuple[str, str]]:
    files = sorted([*GITHUB.rglob("*.yml"), *GITHUB.rglob("*.yaml")])
    return [
        (str(f.relative_to(REPO_ROOT)), value)
        for f in files
        for value in _external_uses(f.read_text(encoding="utf-8"))
    ]


def test_every_action_is_pinned_to_a_commit_with_its_version() -> None:
    uses = _all_uses()
    assert uses, "found no `uses:` line at all; the search is broken"
    loose = [f"{f}: {value}" for f, value in uses if not _PINNED.fullmatch(value)]
    assert not loose, (
        "these actions are not pinned as `owner/repo@<40-character SHA> # vX.Y.Z`:\n"
        + "\n".join(loose)
    )


def test_no_action_is_written_where_the_check_cannot_see_it() -> None:
    files = sorted([*GITHUB.rglob("*.yml"), *GITHUB.rglob("*.yaml")])
    unseen = {f.name: u for f in files if (u := _unseen(f.read_text(encoding="utf-8")))}
    assert not unseen, f"write `uses:` on a line of its own: {unseen}"


def test_a_step_in_flow_notation_is_found() -> None:
    pinned = "actions/checkout@" + "a" * 40
    text = f"steps:\n  - uses: {pinned} # v5.1.0\n  - {{uses: actions/cache@v4}}\n"
    assert _unseen(text) == ["actions/cache@v4"]

    twice = f"steps:\n  - uses: {pinned} # v5.1.0\n  - {{uses: {pinned}}}\n"
    assert _unseen(twice) == [pinned]


def test_one_version_of_each_action() -> None:
    pins: dict[str, set[str]] = {}
    for _, value in _all_uses():
        if m := _PINNED.fullmatch(value):
            pins.setdefault(m[1], set()).add(f"{m[2]} # {m[3]}")
    mixed = {action: sorted(found) for action, found in pins.items() if len(found) > 1}
    assert not mixed, f"different versions of the same action: {mixed}"


@pytest.mark.parametrize(
    "value",
    [
        "actions/checkout@v5",
        "actions/checkout@main",
        "actions/checkout@fbc6f39",
        "actions/checkout@" + "a" * 40,
        "actions/checkout@" + "a" * 40 + " # v5",
        "docker://alpine:3",
    ],
)
def test_a_loose_reference_is_found(value: str) -> None:
    found = _external_uses(f"steps:\n  - uses: {value}\n")
    assert found == [value]
    assert not _PINNED.fullmatch(found[0])


def test_a_local_action_needs_no_pin() -> None:
    assert _external_uses("  - uses: ./.github/actions/nexus-config-tfvars\n") == []


def test_the_server_installs_the_same_checked_cloudflared_as_the_runner() -> None:
    tf = MAIN_TF.read_text(encoding="utf-8")
    server = re.findall(r'CLOUDFLARED_VERSION="([^"]+)"', tf)
    runner = re.findall(
        r'cloudflared/amd64 \| cloudflared/arm64\)\s+VERSION="([^"]+)"',
        INSTALL_TOOL.read_text(encoding="utf-8"),
    )
    assert len(server) == 1
    assert server == runner
    assert "cloudflared/releases/latest" not in tf

    checksums = re.findall(r'CLOUDFLARED_SHA256="([0-9a-f]{64})"', tf)
    assert len(set(checksums)) == 2, "one checksum per architecture"


_PACKAGE = b"stands in for the package"

_FAKES = {
    "curl": f"""#!{sys.executable}
import os, sys
open(sys.argv[sys.argv.index("--output") + 1], "wb").write({_PACKAGE!r})
open(os.environ["FAKE_LOG"], "a").write("download " + sys.argv[-1] + "\\n")
""",
    "dpkg": f"""#!{sys.executable}
import os, sys
if sys.argv[1] == "--print-architecture":
    print(os.environ["FAKE_ARCH"])
else:
    open(os.environ["FAKE_LOG"], "a").write("install\\n")
""",
    # The real comparison; macOS may have no `sha256sum`.
    "sha256sum": f"""#!{sys.executable}
import hashlib, sys
want, name = sys.stdin.read().split()
sys.exit(hashlib.sha256(open(name, "rb").read()).hexdigest() != want)
""",
    "cloudflared": "#!/bin/sh\n",
}


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("matches", [True, False])
def test_the_server_installs_only_a_matching_package(
    tmp_path: Path, arch: str, matches: bool
) -> None:
    """Runs the block from main.tf, as the server does: under `set -e`."""
    tf = MAIN_TF.read_text(encoding="utf-8")
    end = "command -v cloudflared"
    start = tf.index('CLOUDFLARED_VERSION="')
    block = tf[start : tf.index("\n", tf.index(end, start))]
    if matches:
        block = re.sub(r"[0-9a-f]{64}", hashlib.sha256(_PACKAGE).hexdigest(), block)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in _FAKES.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    log = tmp_path / "log"
    result = subprocess.run(
        ["bash", "-c", f"set -e\n{block}\necho reached the end"],
        cwd=tmp_path,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_LOG": str(log),
            "FAKE_ARCH": arch,
        },
        capture_output=True,
        text=True,
        check=False,
    )

    download, *rest = log.read_text().splitlines()
    assert download.endswith(f"/cloudflared-linux-{arch}.deb")
    if matches:
        assert result.returncode == 0, result.stderr
        assert rest == ["install"]
    else:
        assert result.returncode != 0
        assert rest == []
        assert "does not match its pinned checksum" in result.stderr
        assert "reached the end" not in result.stdout
