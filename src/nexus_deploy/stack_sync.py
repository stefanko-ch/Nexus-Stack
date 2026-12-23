"""Per-stack rsync + disabled-stack cleanup.

Two pieces of the deploy pipeline live here:

* Per-stack rsync loop — for every entry in ``$ENABLED_SERVICES``,
  rsync ``stacks/<svc>/`` → ``nexus:/opt/docker-server/stacks/<svc>/``.
  Missing local stack folders produce a yellow warning and are skipped.
* Disabled-stack cleanup — server-side bash loop that walks
  ``/opt/docker-server/stacks/*/``, ``docker compose down`` + ``rm -rf``
  any folder NOT in ``$ENABLED_SERVICES``. Idempotent on re-run.
  A database the teardown backs up is dumped before its stack goes.

Two transports:

1. **Local rsync** (one subprocess per service) via
   :func:`_remote.rsync_to_remote`. Each service rsyncs independently
   so a single failure doesn't abort the rest of the loop — partial
   failures continue with a per-service ``failed`` counter.
2. **Server-side cleanup script** via :func:`_remote.ssh_run_script`
   (stdin) — one ssh round-trip. The list of enabled service names
   is interpolated as a single ``shlex.quote``'d bash string literal
   and matched line-exactly with ``grep -qFx`` (defence in depth: a
   hypothetical service name containing regex metachars couldn't
   false-positive against a similar folder name on the server).

Path safety: every service name passes ``^[A-Za-z0-9._-]+$`` before
being interpolated into either the rsync remote target OR the
server-side bash. A name that fails validation is recorded as
``RsyncResult(status='failed', detail='unsafe name')`` and excluded
from the cleanup script's enabled-set, so the cleanup loop will
(correctly) treat it as disabled and remove any folder that happens
to match — there is no "safe" interpretation of an unsafe name.
Operators see the warning and can fix the upstream
``$ENABLED_SERVICES`` list.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from nexus_deploy import _remote
from nexus_deploy.s3_persistence import SWITCHED_OFF_DUMPS_DIR, PostgresDumpTarget
from nexus_deploy.s3_restore import RESTORED_DATABASES_DIR, standard_targets

# Canonical location on the nexus server where every stack's
# ``docker-compose.yml`` lives. Adjacent stacks are sibling folders
# under here.
_REMOTE_STACKS_DIR = "/opt/docker-server/stacks"

# Path-safety regex (R5 invariant): every service name must match
# this before we interpolate it into a shell command, an rsync remote
# spec, or a server-side bash loop. ``[A-Za-z0-9._-]`` is the same
# allow-list seeder.py uses for repo-path segments and forgejo.py uses
# for URL segments — broad enough for every existing stack name in
# the repo (jupyter, marimo, seaweedfs-filer, …) but tight enough
# that no shell metachar, newline, or whitespace can sneak through.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")

# RESULT-line shape from the cleanup script — same wire-format family
# as compose_runner / seeder / secret_sync.
_RESULT_PATTERN = re.compile(
    r"^RESULT stopped=(?P<stopped>\d+) removed=(?P<removed>\d+) failed=(?P<failed>\d+)$",
    re.MULTILINE,
)


@dataclass(frozen=True)
class RsyncResult:
    """Per-service rsync outcome.

    ``status`` values:

    * ``synced`` — rsync exited 0; the service's stacks/<svc>/ dir
      now matches the server's copy.
    * ``missing-local`` — local stacks/<svc>/ does NOT exist; the
      runner emits a yellow warning and continues with the next
      service.
    * ``failed`` — rsync exited non-zero (transport problem, permission
      issue, broken pipe), OR the service name failed path-safety.
      ``detail`` carries the rc / reason for the operator log.

    ``stderr_excerpt`` carries the captured rsync stderr (truncated)
    when status='failed' due to rsync rc≠0. Empty for the other two
    statuses. The CLI surfaces it as an indented block after the
    per-service ✗ line so operators see WHY the rsync failed
    (``_remote.rsync_to_remote`` uses ``capture_output=True``, so
    forwarding stderr explicitly is what surfaces the diagnostic;
    PR #523 R2 finding).
    """

    service: str
    status: Literal["synced", "missing-local", "failed"]
    detail: str = ""
    stderr_excerpt: str = ""


@dataclass(frozen=True)
class CleanupResult:
    """Counters from the server-side cleanup loop.

    ``stopped`` counts services where ``docker compose down`` ran
    successfully (their ``docker-compose.yml`` was present).
    ``removed`` counts service folders that ``rm -rf`` cleared. Both
    are strictly per-disabled-service — already-missing folders aren't
    touched. ``failed`` is incremented once per ``docker compose down``
    failure AND once per ``rm -rf`` failure, so a single disabled
    service whose compose-down crashes BUT whose folder is still
    successfully removed contributes ``failed=1 removed=1`` (the
    counts intentionally do not sum to "number of disabled services" —
    they each count distinct sub-failures). A disabled service with
    no compose.yml that ``rm -rf`` succeeds on increments ``removed``
    only.
    """

    stopped: int
    removed: int
    failed: int

    @property
    def is_success(self) -> bool:
        """True iff zero failures."""
        return self.failed == 0


@dataclass(frozen=True)
class StackSyncResult:
    """Aggregate of the rsync loop + cleanup step.

    ``cleanup`` is ``None`` when the cleanup step never ran (e.g.
    transport failure raising before script execution) OR the script
    ran but produced no parseable RESULT line — caller (CLI) maps
    both to rc=2.
    """

    rsync: tuple[RsyncResult, ...]
    cleanup: CleanupResult | None

    @property
    def synced(self) -> int:
        return sum(1 for r in self.rsync if r.status == "synced")

    @property
    def missing(self) -> int:
        return sum(1 for r in self.rsync if r.status == "missing-local")

    @property
    def failed_rsync(self) -> int:
        return sum(1 for r in self.rsync if r.status == "failed")

    @property
    def is_success(self) -> bool:
        if self.failed_rsync > 0:
            return False
        if self.cleanup is None:
            return False
        return self.cleanup.is_success


# ---------------------------------------------------------------------------
# Pure logic — name validation + cleanup-script rendering.
# ---------------------------------------------------------------------------


def _is_safe_name(name: str) -> bool:
    """True iff ``name`` matches the allow-list regex AND is not a
    path-traversal segment.

    The regex ``[A-Za-z0-9._-]+`` permits ``.`` and ``..`` since both
    are dots-only strings. We reject those explicitly: an enabled
    service name of ``..`` would make ``local_stacks_dir / ".."``
    escape the stacks directory on the local side and the rsync
    target ``nexus:/opt/docker-server/stacks/../..`` escape the
    remote stacks dir. ``.`` is similarly meaningless and the same
    class of error. (Round-1 PR #523 finding.)
    """
    if name in (".", ".."):
        return False
    return bool(_SAFE_NAME.match(name))


def _render_dump_calls(databases: Iterable[PostgresDumpTarget], marker_dir: str) -> str:
    """One ``dump_database`` call per database, joined with ``&&``."""
    calls = [
        "dump_database "
        + " ".join(
            shlex.quote(value)
            for value in (
                pg.container,
                pg.database,
                pg.user,
                str(PurePosixPath(marker_dir) / pg.container),
            )
        )
        for pg in databases
    ]
    return " &&\n        ".join(calls) or "true"


def render_cleanup_script(
    enabled: list[str],
    *,
    stacks_dir: str = _REMOTE_STACKS_DIR,
    databases: Iterable[PostgresDumpTarget] = (),
    dumps_dir: str = SWITCHED_OFF_DUMPS_DIR,
    marker_dir: str = RESTORED_DATABASES_DIR,
) -> str:
    """Render the server-side bash that removes disabled stacks.

    The enabled list is interpolated as a single ``shlex.quote``'d
    multi-line string literal; ``grep -qFx`` matches the current
    folder name against it line-exactly. ``-F`` treats the pattern
    as a fixed string (regex metachars in a hypothetical future stack
    name don't matter), ``-x`` requires the entire line to match (so
    "jupyter" doesn't false-positive against "jupyter-old"), ``--``
    terminates options so a name starting with ``-`` doesn't get
    parsed as a flag.

    Caller MUST pre-validate names with :func:`_is_safe_name` —
    rendering does not re-check, and an unsafe name reaching this
    function is a programming error. The CLI / orchestrator is the
    last line of defence; this module's tests pin the name-validation
    contract via :func:`run_stack_sync`.

    ``databases`` are the ones a teardown backs up. The teardown dumps only
    a running database, so one whose stack goes away here is dumped first
    (#931). If that fails, the stack stays as it is and counts as failed.
    A database without its file in ``marker_dir`` is not dumped: it was
    never restored on this server, so R2 holds the data and it does not.
    """
    stacks_q = shlex.quote(stacks_dir)
    enabled_blob = shlex.quote("\n".join(enabled))
    dumps_q = shlex.quote(dumps_dir)
    dump_calls = _render_dump_calls(databases, marker_dir)

    return f"""set -euo pipefail

STACKS_DIR={stacks_q}
ENABLED_LIST={enabled_blob}
DUMPS_DIR={dumps_q}

# Dump one database if its container belongs to $stack_dir.
dump_database() {{
    local container=$1 database=$2 user=$3 marker=$4 names state workdir tmp
    # Only a listing without the container says that it is absent; a docker
    # that does not answer must not pass for that.
    names=$(docker ps -a --format '{{{{.Names}}}}') || return 1
    grep -qxF -- "$container" <<< "$names" || return 0
    state=$(docker inspect --type container --format '{{{{.State.Running}}}} {{{{index .Config.Labels "com.docker.compose.project.working_dir"}}}}' "$container") || return 1
    workdir=${{state#* }}
    [ "$workdir" -ef "$stack_dir" ] || return 0
    [ -e "$marker" ] || return 0
    if [ "${{state%% *}}" != "true" ]; then
        echo "  ⚠ $container is not running, so $database is not backed up as it is now" >&2
        return 0
    fi
    # Renamed into place only when complete; an older dump stays otherwise.
    mkdir -p "$DUMPS_DIR" && chmod 700 "$DUMPS_DIR" &&
        tmp=$(mktemp "$DUMPS_DIR/.$database.XXXXXX") || return 1
    if docker exec "$container" pg_dump -U "$user" -d "$database" -F c | gzip -9 > "$tmp" &&
        mv -f "$tmp" "$DUMPS_DIR/$database.dump.gz"; then
        echo "  Dumped $database for the next backup" >&2
        return 0
    fi
    rm -f "$tmp"
    return 1
}}

dump_databases() {{
    {dump_calls}
}}

STOPPED=0
REMOVED=0
FAILED=0

for stack_dir in "$STACKS_DIR"/*/; do
    [ -d "$stack_dir" ] || continue
    name=$(basename "$stack_dir")
    if printf '%s\\n' "$ENABLED_LIST" | grep -qFx -- "$name"; then
        continue
    fi
    if [ -f "${{stack_dir}}docker-compose.yml" ]; then
        if ! dump_databases; then
            echo "  ✗ could not back up the database of $name; leaving the stack running" >&2
            FAILED=$((FAILED+1))
            continue
        fi
        echo "  Stopping $name (disabled)..." >&2
        # Capture compose-down stderr to a tmpfile so a failed down
        # surfaces the underlying error in the deploy log instead of
        # the unhelpful bare-counter "failed=1" the legacy heredoc
        # produced. (Round-1 PR #523 finding: 2>/dev/null + bare
        # counter blocks operator diagnosis.) The tmpfile is read,
        # re-prefixed, forwarded to stderr, and removed in the same
        # block — no leftover state.
        DOWN_STDERR=$(mktemp)
        if ( cd "$stack_dir" && docker compose down 2>"$DOWN_STDERR" >/dev/null ); then
            STOPPED=$((STOPPED+1))
        else
            echo "  ⚠ docker compose down failed for $name" >&2
            sed 's/^/      /' "$DOWN_STDERR" >&2
            FAILED=$((FAILED+1))
            # NOTE: we do NOT `continue` here. A stuck container
            # shouldn't block folder removal (the next deploy will
            # re-rsync if the stack is re-enabled). The down-failure
            # is counted but the removal still runs, keeping the
            # cleanup loop idempotent (PR #523 R1 finding).
        fi
        rm -f "$DOWN_STDERR"
    fi
    echo "  Removing $name stack folder..." >&2
    if rm -rf "$stack_dir"; then
        REMOVED=$((REMOVED+1))
    else
        echo "  ⚠ rm -rf failed for $name" >&2
        FAILED=$((FAILED+1))
    fi
done

echo "RESULT stopped=$STOPPED removed=$REMOVED failed=$FAILED"
"""


def parse_cleanup_result(stdout: str) -> CleanupResult | None:
    """Extract the ``RESULT`` line from the cleanup-script stdout.

    Returns None if no parseable RESULT — caller treats that as a
    hard transport failure (same defensive parse as compose_runner).
    """
    match = _RESULT_PATTERN.search(stdout)
    if match is None:
        return None
    g = match.groupdict()
    return CleanupResult(
        stopped=int(g["stopped"]),
        removed=int(g["removed"]),
        failed=int(g["failed"]),
    )


# ---------------------------------------------------------------------------
# Side-effect functions — rsync loop + cleanup orchestration.
# ---------------------------------------------------------------------------


RsyncRunner = Callable[[Path, str], subprocess.CompletedProcess[str]]
ScriptRunner = Callable[[str], subprocess.CompletedProcess[str]]


def rsync_enabled_stacks(
    local_stacks_dir: Path,
    enabled: list[str],
    *,
    rsync_runner: RsyncRunner | None = None,
    remote_stacks_dir: str = _REMOTE_STACKS_DIR,
    host: str = "nexus",
) -> tuple[RsyncResult, ...]:
    """Rsync each enabled service's local stack folder to the server.

    One rsync subprocess per service. A failed rsync produces a
    ``failed`` RsyncResult with the rc in ``detail``; the loop
    continues for the remaining services (partial failures don't
    abort the whole stack-sync step).

    ``rsync_runner`` is a dependency-injection seam for tests.
    Production callers leave it None and get :func:`_remote.rsync_to_remote`,
    which wraps ``rsync -aq`` with capture_output. ``-aq`` (rather
    than ``-av``) is deliberate: rsync's per-file output for an
    entire stack tree (n8n's node_modules alone is thousands of
    files) would dominate the deploy log; capture_output gives us
    the diagnostic on failure without the happy-path noise.
    """
    runner = rsync_runner or (lambda local, remote: _remote.rsync_to_remote(local, remote))
    results: list[RsyncResult] = []
    for svc in enabled:
        if not _is_safe_name(svc):
            results.append(
                RsyncResult(
                    service=svc,
                    status="failed",
                    detail="unsafe name (must match [A-Za-z0-9._-]+)",
                ),
            )
            continue
        local = local_stacks_dir / svc
        if not local.is_dir():
            results.append(RsyncResult(service=svc, status="missing-local"))
            continue
        try:
            runner(local, f"{host}:{remote_stacks_dir}/{svc}/")
        except subprocess.CalledProcessError as exc:
            # rsync's stderr for a stack-dir push contains only file
            # paths + permission errors — no secrets. We surface it
            # so operators can see WHY a sync failed instead of just
            # the bare rc (Round-2 PR #523 finding: the previous
            # version captured stderr via _remote.rsync_to_remote's
            # capture_output=True but discarded it, leaving only
            # `rsync rc=N` for diagnosis).
            #
            # Truncate at 2000 chars: enough for a screen of file-
            # path errors but bounded so a pathological retry loop
            # can't flood the deploy log. exc.stderr/stdout may be
            # None if the runner was a test stub raising a bare
            # CalledProcessError without those fields populated;
            # default to empty string for both branches.
            stderr = (exc.stderr or "") + (exc.stdout or "")
            excerpt = stderr[-2000:] if len(stderr) > 2000 else stderr
            results.append(
                RsyncResult(
                    service=svc,
                    status="failed",
                    detail=f"rsync rc={exc.returncode}",
                    stderr_excerpt=excerpt.rstrip(),
                ),
            )
            continue
        results.append(RsyncResult(service=svc, status="synced"))
    return tuple(results)


def cleanup_disabled_stacks(
    enabled: list[str],
    *,
    host: str = "nexus",
    script_runner: ScriptRunner | None = None,
    remote_stacks_dir: str = _REMOTE_STACKS_DIR,
) -> CleanupResult | None:
    """Render → exec → parse the server-side cleanup script.

    Filters ``enabled`` through :func:`_is_safe_name` before rendering
    — an unsafe name is silently dropped from the enabled set, which
    means any folder matching that unsafe name on the server WILL be
    removed (the safe-by-default behaviour: an unsafe name in the
    enabled list is itself a configuration error, not a hint to
    preserve folders that match it).

    ``host`` selects which ssh-config alias the cleanup script runs
    against; defaults to ``"nexus"`` for back-compat. ``run_stack_sync``
    passes its own ``host`` so rsync + cleanup target the same alias
    (PR #532 R4 #1).

    Returns None only when the script produced no parseable RESULT
    line (unparseable / missing). Transport-level failures
    (``subprocess.CalledProcessError`` from a non-zero ssh exit,
    ``subprocess.TimeoutExpired`` from a hung connection) propagate
    to the caller — the default runner uses
    :func:`_remote.ssh_run_script` with ``check=True``. The orchestrator
    wraps the call in a try/except and converts those into a
    ``status='failed'`` PhaseResult; direct callers should do the same.
    Docstring corrected in PR #532 R6 #4 (was: "Returns None on
    transport failure or unparseable RESULT line", which falsely
    promised exception-to-None coercion).
    """
    safe_enabled = [s for s in enabled if _is_safe_name(s)]
    script = render_cleanup_script(
        safe_enabled,
        stacks_dir=remote_stacks_dir,
        databases=standard_targets()[0],
    )
    # Detached, so a dropped connection does not fail it (#972). Not
    # retried: a rerun after a drop would find the folders already removed
    # and report failed=0, hiding a `docker compose down` that failed in the
    # first run. The detached path keeps that first run's output.
    runner = script_runner or (lambda s: _remote.ssh_run_script(s, host=host, detached=True))
    completed = runner(script)

    # Forward per-stack diagnostics ("Stopping foo...", "Removing
    # foo...") to local stderr — same Modul-1.2-Round-4 pattern that
    # compose_runner/seeder use.
    for line in completed.stdout.splitlines():
        if not line.startswith("RESULT "):
            sys.stderr.write(line + "\n")

    return parse_cleanup_result(completed.stdout)


def run_stack_sync(
    local_stacks_dir: Path,
    enabled: list[str],
    *,
    rsync_runner: RsyncRunner | None = None,
    script_runner: ScriptRunner | None = None,
    remote_stacks_dir: str = _REMOTE_STACKS_DIR,
    host: str = "nexus",
) -> StackSyncResult:
    """End-to-end orchestrator: rsync each enabled stack, then cleanup
    disabled ones.

    Order matters: rsync runs FIRST so an enabled service that's
    already-disabled-on-the-server gets its compose.yml back before
    the cleanup loop has a chance to see it as "not in enabled" (it
    IS in enabled). The cleanup loop's enabled-list and the rsync
    loop's enabled-list are the same — there's no race window.
    """
    rsync_results = rsync_enabled_stacks(
        local_stacks_dir,
        enabled,
        rsync_runner=rsync_runner,
        remote_stacks_dir=remote_stacks_dir,
        host=host,
    )
    cleanup = cleanup_disabled_stacks(
        enabled,
        host=host,
        script_runner=script_runner,
        remote_stacks_dir=remote_stacks_dir,
    )
    return StackSyncResult(rsync=rsync_results, cleanup=cleanup)
