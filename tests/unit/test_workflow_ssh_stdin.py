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
import shlex
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FILES = sorted(
    [*ROOT.glob(".github/workflows/*.y*ml"), *ROOT.glob(".github/actions/**/action.y*ml")]
)
# timeout's options may carry their argument as the next word (`-k 5`,
# `--signal KILL`), and the duration may be fractional (`60.0`). The two
# option forms are kept disjoint by the lookahead: overlapping ones let
# a line of repeated options be split many ways (CodeQL, ReDoS).
_TAKES_ARG = r"(?:-[ks]|--kill-after|--signal)"
TIMEOUT_SSH = re.compile(
    r"\btimeout\s+"
    rf"(?:{_TAKES_ARG}\s+\S+\s+|(?!{_TAKES_ARG}\s)-\S+\s+)*"
    r"\d+(?:\.\d+)?[smhd]?\s+ssh\b(?P<rest>.*)"
)
CONTINUATION = re.compile(r"\\\n[ \t]*")


def _offenders(text: str) -> list[str]:
    bad = []
    # One logical shell command per entry: an ssh split over `\` lines
    # keeps its flags on the following line.
    for line in CONTINUATION.sub(" ", text).splitlines():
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
    tokens = _words(args)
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


def _words(args: str) -> list[str]:
    """Shell words, so a quoted `-o 'ProxyCommand=ssh -n …'` stays one.

    The line may end inside a quote that closes further down; the words
    read before that point are all the flag scan needs.
    """
    lex = shlex.shlex(args, posix=True)
    lex.whitespace_split = True
    words: list[str] = []
    try:
        for word in lex:
            words.append(word)
    except ValueError:
        pass
    return words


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
    # Nor does one inside a quoted option value.
    proxy = "timeout 60 ssh -o 'ProxyCommand=ssh -n -W %h:%p bastion' nexus true"
    assert _offenders(proxy) == [proxy]


def test_detector_reads_every_timeout_form() -> None:
    for prefix in (
        "timeout 60.0",
        "timeout -k 5 60",
        "timeout -k5 60",
        "timeout --signal KILL 60s",
    ):
        line = f"{prefix} ssh nexus true"
        assert _offenders(line) == [line], prefix
        assert _offenders(f"{prefix} ssh -n nexus true") == [], prefix


def test_detector_regex_is_linear_on_repeated_options() -> None:
    import time

    start = time.perf_counter()
    assert _offenders("timeout " + "-k -! " * 24 + "x") == []
    assert time.perf_counter() - start < 0.5


def test_detector_joins_continued_lines() -> None:
    assert _offenders("timeout 60 ssh \\\n  -n nexus true") == []
    assert _offenders("timeout 60 ssh \\\n  -o BatchMode=yes nexus true") == [
        "timeout 60 ssh  -o BatchMode=yes nexus true"
    ]


def test_the_files_are_found() -> None:
    assert any(p.name == "spin-up.yml" for p in FILES)
