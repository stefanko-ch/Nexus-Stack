"""`timeout … ssh` in a workflow must keep ssh off standard input.

`timeout` starts its command in a background process group. On a runner
that gives each step a terminal, as act does, ssh reading that terminal is
stopped by SIGTTIN, and the stopped process was not ended by `timeout`: a
spin-up under act hung in "Write infrastructure config to D1" until the ssh
was killed by hand. GitHub's hosted runners give steps no terminal, so
nothing there shows the hang. `ssh -n` avoids the read altogether.

Only `-n` among ssh's own options counts. A redirect is not accepted,
because on a single line it cannot be told apart from one inside the
remote command, and neither can a `-n` that belongs to a remote `sed -n`.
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
        if "n" not in _local_flags(m.group("rest")):
            bad.append(line.strip())
    return bad


# ssh options that take an argument (OpenSSH ssh(1) synopsis).
_WITH_ARG = set("BbcDEeFIiJLlmOoPpQRSWw")


def _local_flags(args: str) -> set[str]:
    """Single-letter ssh flags given before the destination."""
    flags: set[str] = set()
    tokens = args.split()
    i = 0
    while i < len(tokens) and tokens[i].startswith("-") and len(tokens[i]) > 1:
        for pos, ch in enumerate(tokens[i][1:], start=1):
            if ch in _WITH_ARG:
                if pos == len(tokens[i]) - 1:
                    i += 1  # the argument is the next token
                break
            flags.add(ch)
        i += 1
    return flags


@pytest.mark.parametrize("path", FILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_timeout_ssh_does_not_read_stdin(path: Path) -> None:
    assert _offenders(path.read_text()) == []


def test_detector_flags_the_original_line() -> None:
    line = "if HOST_FACTS=$(timeout 60 ssh -o BatchMode=yes -o ConnectTimeout=15 nexus \\"
    assert _offenders(line) == [line]
    assert _offenders(line.replace("ssh -o", "ssh -n -o")) == []
    assert _offenders(line.replace("ssh -o", "ssh -no")) == []  # -n -o, bundled
    # "n" here is the -o argument's first letter, not a flag.
    assert _offenders(line.replace("-o BatchMode=yes", "-onone")) == [
        line.replace("-o BatchMode=yes", "-onone")
    ]
    assert _offenders(line.replace("ssh -o BatchMode=yes", "ssh -nqo BatchMode=yes")) == []
    # A -n that belongs to the remote command protects nothing locally.
    remote = "timeout 60 ssh nexus 'docker --version | sed -n \"s/,.*//p\"'"
    assert _offenders(remote) == [remote]


def test_the_files_are_found() -> None:
    assert any(p.name == "spin-up.yml" for p in FILES)
