"""`timeout … ssh` in a workflow must keep ssh off standard input.

`timeout` starts its command in a background process group. On a runner
that gives each step a terminal, as act does, ssh reading that terminal is
stopped by SIGTTIN, and the stopped process was not ended by `timeout`: a
spin-up under act hung in "Write infrastructure config to D1" until the ssh
was killed by hand. GitHub's hosted runners give steps no terminal, so
nothing there shows the hang. `ssh -n` (or a `< /dev/null` redirect) avoids
the read altogether.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FILES = sorted(
    [*ROOT.glob(".github/workflows/*.y*ml"), *ROOT.glob(".github/actions/*/action.y*ml")]
)
TIMEOUT_SSH = re.compile(r"\btimeout\s+(?:-\S+\s+)*\d+[smh]?\s+ssh\b(?P<rest>.*)")


def _offenders(text: str) -> list[str]:
    bad = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        m = TIMEOUT_SSH.search(line)
        if not m:
            continue
        args = m.group("rest")
        if re.search(r"(^|\s)-n(\s|$)", args) or re.search(r"(?<![0-9])<\s*/dev/null", args):
            continue
        bad.append(line.strip())
    return bad


@pytest.mark.parametrize("path", FILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_timeout_ssh_does_not_read_stdin(path: Path) -> None:
    assert _offenders(path.read_text()) == []


def test_detector_flags_the_original_line() -> None:
    line = "if HOST_FACTS=$(timeout 60 ssh -o BatchMode=yes -o ConnectTimeout=15 nexus \\"
    assert _offenders(line) == [line]
    assert _offenders(line.replace("ssh -o", "ssh -n -o")) == []
    assert _offenders(line.replace("nexus \\", "nexus true < /dev/null")) == []
    assert _offenders(line.replace("nexus \\", "nexus true 2>/dev/null")) != []


def test_the_files_are_found() -> None:
    assert any(p.name == "spin-up.yml" for p in FILES)
