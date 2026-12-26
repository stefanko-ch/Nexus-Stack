"""Parallel ``docker compose up`` runner.

Walks the enabled-services list, expands virtual services to their
parent stacks, starts each stack via ``docker compose up -d --build``
in parallel via bash ``&``/``wait``, and verifies each container made
it into ``docker ps``.

Server-side bash loop, consistent with :mod:`infisical` /
:mod:`secret_sync` / :mod:`seeder`: one SSH round-trip; the rendered
script is testable as a string.

Eight rounds of hardening preserved (one regression test per round in
``tests/unit/test_compose_runner.py``):

R1. ``set -euo pipefail`` first executable line.
R2. Per-stack firewall override applied when
    ``docker-compose.firewall.yml`` exists on the server.
R3. Background-jobs + ``wait`` for parallel deploy; failed PIDs
    surface via the per-service exit code.
R4. ``docker ps`` verification — a container that ``compose up``
    "succeeded" but didn't actually start (e.g. immediate exit due
    to bad config) is counted as failed.
R5. Virtual-service deduplication: a parent stack started for one
    virtual service is NOT started a second time when another
    virtual service from the same parent appears.
R6. Deferred services skipped (woodpecker — depends on Forgejo OAuth
    credentials, started by the post-bootstrap pipeline).
R7. ``set -a`` + ``source /opt/docker-server/stacks/.env`` exports
    image-version pins to the compose-up environment.
R8. RESULT line emitted at end with started/failed counts; orchestrator
    parses it instead of grepping stdout for emoji.

A container that keeps running through a redeploy is recreated when a file
mounted into it changed (#811); see ``up_stack`` in the rendered script.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass

from nexus_deploy import _remote

# Hardcoded deploy-config: parent-stack mapping and deferred services.
# New stacks that fit one of the two patterns get added here.
#
# ``_VIRTUAL_SERVICES`` is derived from ``_STACK_PARENTS.keys()``
# rather than maintained as a separate frozenset so the two can't
# drift — previously they were both manually listed and a round-4
# review pointed out the duplication risk (a service could be treated
# as virtual yet have no parent mapping → skipped from leaves AND
# from parents → silently never started).
_STACK_PARENTS: dict[str, str] = {
    "seaweedfs-filer": "seaweedfs",
    "seaweedfs-manager": "seaweedfs",
}
_VIRTUAL_SERVICES: frozenset[str] = frozenset(_STACK_PARENTS.keys())
_DEFERRED_SERVICES: frozenset[str] = frozenset({"woodpecker"})

# Server-side stacks dir.
_REMOTE_STACKS_DIR = "/opt/docker-server/stacks"

# Server-side env file with image-version pins; sourced into the
# compose-up environment via `set -a; source ...; set +a`.
_REMOTE_GLOBAL_ENV = "/opt/docker-server/stacks/.env"

# RESULT-line shape (same wire-format family as infisical / secret_sync
# / seeder — `RESULT key=value key=value`). started/failed are counts;
# the human-readable per-service status reaches the operator via stderr
# warnings forwarded from the remote loop.
_RESULT_PATTERN = re.compile(
    r"^RESULT started=(?P<started>\d+) failed=(?P<failed>\d+)$",
    re.MULTILINE,
)


@dataclass(frozen=True)
class ComposeUpResult:
    """Counters parsed from the remote ``RESULT`` line.

    ``started`` counts services that both reported ``compose up``
    success AND were observed in ``docker ps`` afterwards (R4
    invariant). ``failed`` counts everything else: compose-up
    non-zero exit, container missing from ``docker ps`` post-up,
    missing ``docker-compose.yml`` for an enabled service.
    """

    started: int
    failed: int

    @property
    def is_success(self) -> bool:
        """True iff zero failures."""
        return self.failed == 0


# ---------------------------------------------------------------------------
# Pure-logic helpers — virtual-service resolution.
# ---------------------------------------------------------------------------


def expand_targets(enabled: list[str]) -> tuple[list[str], list[str]]:
    """Resolve the enabled list into (parent_stacks, leaf_stacks).

    Parent stacks are derived from the ``_STACK_PARENTS`` map for any
    virtual service in ``enabled``. Each parent is added once even if
    multiple virtual children are enabled (R5). Leaf stacks are the
    remaining services minus virtuals, parents-already-included, and
    deferred services (R6).

    Returns the two lists in source order so operators can correlate
    the per-service log lines with the input order.
    """
    parents: list[str] = []
    seen_parents: set[str] = set()
    for svc in enabled:
        parent = _STACK_PARENTS.get(svc)
        if parent and parent not in seen_parents:
            parents.append(parent)
            seen_parents.add(parent)

    leaves: list[str] = []
    seen_leaves: set[str] = set()
    for svc in enabled:
        if svc in _VIRTUAL_SERVICES:
            continue
        if svc in seen_parents:
            continue  # already covered as a parent above
        if svc in _DEFERRED_SERVICES:
            continue
        if svc in seen_leaves:
            continue
        leaves.append(svc)
        seen_leaves.add(svc)

    return parents, leaves


# ---------------------------------------------------------------------------
# Bash rendering — produces the server-side script that
# `_remote.ssh_run_script` will exec via stdin.
# ---------------------------------------------------------------------------


def _render_notebook_prep(path: str, owner: str, old_volume: str) -> str:
    """Prepare a notebook stack's backed-up bind mount before compose up.

    1. ``mkdir -p``: the restore only creates it when R2 holds data for
       it, and a bind source Docker creates itself is root-owned.
    2. One-time move off the named volume the stack used before it was
       backed up. On a server that still has that volume, switching the
       mount to the empty host directory would hide the students' work,
       and the next teardown would snapshot the empty directory. Copied
       only while the directory is empty, so it never overwrites and
       runs once. The volume itself is left in place, as a fallback.
       Any container still using the volume is stopped first: on a
       running server the old container keeps writing to the volume
       until compose up replaces it, and those writes would miss the
       copy. compose up starts the stack again right after.
       The copy goes to a sibling directory that replaces the empty one
       only once it is complete. A copy that fails halfway therefore
       leaves the target empty, so the next spin-up migrates again
       instead of finding a non-empty directory and skipping.
    3. Ownership, per file rather than on the top-level directory only:
       a restore into a directory that already has the right owner
       (a re-run after a spin-up that failed before marking the host)
       leaves root-owned files below it, which code-server (coder) and
       Jupyter (jovyan) cannot write. ``find`` only stats a correctly
       owned tree and chowns just what is wrong.
    """
    uid, gid = owner.split(":")
    p = shlex.quote(path)
    vol = shlex.quote(old_volume)
    tmp = shlex.quote(path + ".migrating")
    return (
        f"\nmkdir -p {p}\n"
        f'if [ -z "$(ls -A {p})" ] '
        f"&& OLD_MOUNT=$(docker volume inspect -f '{{{{.Mountpoint}}}}' {vol} 2>/dev/null) "
        f'&& [ -n "$(ls -A "$OLD_MOUNT")" ]; then\n'
        f"  USERS=$(docker ps -q --filter volume={vol})\n"
        f'  if [ -n "$USERS" ]; then docker stop $USERS >/dev/null; fi\n'
        f"  rm -rf {tmp}\n"
        f"  mkdir {tmp}\n"
        f'  cp -a "$OLD_MOUNT"/. {tmp}/\n'
        f"  rmdir {p}\n"
        f"  mv {tmp} {p}\n"
        f'  echo "  migrated docker volume {old_volume} into {path}"\n'
        f"fi\n"
        f"find {p} \\( ! -user {uid} -o ! -group {gid} \\) -exec chown -h {owner} {{}} +\n"
    )


# Stacks whose compose file joins the external `ollama-internal` network,
# Ollama's only network. Any of them enabled means the network must exist
# before compose up, whether or not Ollama itself is enabled.
_OLLAMA_CLIENTS = (
    "ollama",
    "litellm",
    "langflow",
    "flowise",
    "open-notebook",
    "anythingllm",
    "perplexica",
    "gpt-researcher",
)


# Backed-up bind mounts of stacks whose container runs as a non-root user,
# keyed by service: (host path, owner the image's process runs as). Docker
# creates a missing bind source root-owned, and so does the R2 restore, so
# without this the container cannot write its own data directory. Newer
# stacks register here instead of growing another *_prep flag; the paths
# must match their compose files and s3_restore.standard_targets, which
# tests/unit/test_compose_runner.py checks.
_DATA_DIRS: dict[str, tuple[str, str]] = {
    "langflow": ("/mnt/nexus-data/langflow", "1000:0"),
    "label-studio": ("/mnt/nexus-data/label-studio", "1001:0"),
    "memgraph": ("/mnt/nexus-data/memgraph", "101:103"),
    "flowise": ("/mnt/nexus-data/flowise", "1000:1000"),
    "nifi": ("/mnt/nexus-data/nifi", "1000:1000"),
    "hop": ("/mnt/nexus-data/hop", "501:501"),
}

# Backed-up bind mounts that replaced a named volume, keyed by service:
# (host path, owner, the old volume). Rendered with _render_notebook_prep,
# which copies a still-existing volume into the empty directory once. Only a
# server restored by the removed snapshot lifecycle could still hold such a
# volume; on a freshly built one there is nothing to copy.
_MIGRATED_DATA_DIRS: dict[str, tuple[str, str, str]] = {
    # Open WebUI in the ollama stack (compose project `ollama`).
    "ollama": ("/mnt/nexus-data/open-webui", "0:0", "ollama_open-webui-data"),
}


def _render_data_dir_prep(path: str, owner: str) -> str:
    """``mkdir -p`` plus a per-file ownership fix, like the notebook prep
    without its one-time volume migration: these stacks never used a
    named volume. ``find`` only stats a correctly owned tree."""
    uid, gid = owner.split(":")
    p = shlex.quote(path)
    return (
        f"\nmkdir -p {p}\n"
        f"find {p} \\( ! -user {uid} -o ! -group {gid} \\) -exec chown -h {owner} {{}} +\n"
    )


# How long the compose-up script waits for a stack's one-shot `-init`
# containers to finish (#976). bytebase-init polls its main service for up
# to 300 s and on-failure:3 may restart it; the wait is shared by all
# stacks, which start in parallel. compose-up runs detached, so a long wait
# does not hold an SSH session open.
_INIT_WAIT_S = 420
_INIT_POLL_S = 5


def render_remote_script(
    *,
    parents: list[str],
    leaves: list[str],
    init_wait_s: int = _INIT_WAIT_S,
    init_poll_s: int = _INIT_POLL_S,
    data_dirs: tuple[tuple[str, str], ...] = (),
    migrated_data_dirs: tuple[tuple[str, str, str], ...] = (),
    dify_storage_prep: bool = False,
    metabase_storage_prep: bool = False,
    ollama_internal_network_prep: bool = False,
    hedgedoc_uploads_prep: bool = False,
    planka_data_prep: bool = False,
    jupyter_work_prep: bool = False,
    marimo_notebooks_prep: bool = False,
    code_server_home_prep: bool = False,
    kestra_storage_prep: bool = False,
    stacks_dir: str = _REMOTE_STACKS_DIR,
    global_env: str = _REMOTE_GLOBAL_ENV,
    proc_dir: str = "/proc",
) -> str:
    """Render the bash that does parallel ``docker compose up`` + verify.

    All inputs are shlex-quoted. Service names land in a bash array
    (one per line, quoted) so spaces / special chars in a hypothetical
    future stack name can't break the loop.

    The script:
      1. ``set -euo pipefail``, ``set -a``+source the global env
         (image-version pins).
      2. Pre-deploy hooks (e.g. Dify storage perms) gated on flags.
      3. Spawn ``docker compose up -d --build`` in the background
         for every parent stack AND every leaf stack — PIDs from
         both tiers accumulate in a single ``PIDS`` array, no
         barrier between them. (Acceptable because parents and
         leaves don't share docker-compose YAML or container
         dependencies in practice — the parent/leaf split is just
         a virtual-service-mapping convention, not a startup-order
         constraint.) Each leaf invocation also applies
         ``-f docker-compose.firewall.yml`` when present on disk.
         Each background job then recreates the containers that
         still read an old copy of a mounted file (#811).
      4. ``wait`` each PID, then verify the container is in
         ``docker ps`` (R4 — fixed-string + line-exact grep). The
         rendered bash splits per-service ✓ to stdout and ✗ to
         stderr, but ``_remote.ssh_run_script(merge_stderr=True)``
         merges them on capture, and ``run_compose_up`` then
         forwards every non-RESULT line to local stderr. Net
         operator UX: both ✓ and ✗ land in the workflow-log
         stderr stream alongside the bash warnings, in source
         order. A future paramiko refactor could preserve the
         split if desired.
      5. Emit the RESULT line on stdout.
    """
    stacks_q = shlex.quote(stacks_dir)
    env_q = shlex.quote(global_env)
    proc_q = shlex.quote(proc_dir)
    parents_q = " ".join(shlex.quote(p) for p in parents)
    leaves_q = " ".join(shlex.quote(le) for le in leaves)

    dify_block = ""
    if dify_storage_prep:
        # Dify API/worker run as uid 1001; storage + plugins dirs
        # need ownership to match. Idempotent.
        dify_block = """
mkdir -p /mnt/nexus-data/dify/storage /mnt/nexus-data/dify/plugins
chown -R 1001:1001 /mnt/nexus-data/dify/storage /mnt/nexus-data/dify/plugins
"""

    # `ollama-internal` is the cross-stack bridge LiteLLM uses to reach
    # the Ollama container by service name when both stacks are enabled.
    # Both compose files (stacks/ollama, stacks/litellm) declare the
    # network as `external: true` so neither owns the lifecycle —
    # without a pre-existing network of that name, `docker compose up`
    # aborts with "network ollama-internal declared as external, but
    # could not be found" BEFORE the container is even created. We
    # pre-create here, idempotently, whenever either stack is enabled.
    #
    # The symmetric `external: true` design (vs. having Ollama own the
    # network as compose-managed) avoids a subtle race in the joint
    # LiteLLM+Ollama case: parallel `docker compose up` for both
    # parents would otherwise have one project try to create a network
    # the other one expects to find, and Compose's tolerance for
    # pre-existing networks varies by version.
    #
    # `docker network create --label` is idempotent enough for our
    # purposes via the inspect-guard (exit 0 if exists, exit 1 if
    # not — wrapped in a short-circuit `||`). The label lets ops
    # tell apart nexus-managed networks from operator-created ones
    # when troubleshooting.
    ollama_internal_block = ""
    if ollama_internal_network_prep:
        ollama_internal_block = """
docker network inspect ollama-internal >/dev/null 2>&1 || \\
    docker network create --label managed-by=nexus-stack ollama-internal
"""

    # HedgeDoc bind-mounts /mnt/nexus-data/hedgedoc/uploads onto its
    # /hedgedoc/public/uploads so the R2 snapshot/restore cycle can
    # rsync user-uploaded images. The container's `hedgedoc` user is
    # UID/GID 10000 (verified via `id` against the upstream image);
    # without an explicit chown the bind-mount inherits root-owned and
    # the first image upload fails with EACCES. Idempotent mkdir + a
    # guarded chown — the chown only fires when the existing owner is
    # NOT 10000:10000, so a re-deploy on an already-populated path
    # doesn't walk the entire tree.
    hedgedoc_block = ""
    if hedgedoc_uploads_prep:
        hedgedoc_block = """
mkdir -p /mnt/nexus-data/hedgedoc/uploads
if [ "$(stat -c '%u:%g' /mnt/nexus-data/hedgedoc/uploads)" != "10000:10000" ]; then
  chown -R 10000:10000 /mnt/nexus-data/hedgedoc/uploads
fi
"""

    # Planka 2.x stores all uploads (attachments, avatars, backgrounds,
    # favicons) under a single /app/data dir, bind-mounted from
    # /mnt/nexus-data/planka/data so the R2 snapshot/restore cycle can
    # rsync it. The container runs as uid/gid 1000 (the node user);
    # without an explicit chown the bind-mount inherits root-owned and
    # the first upload fails with EACCES. Same guarded-chown pattern as
    # hedgedoc/metabase — only walks the tree when ownership is wrong.
    planka_block = ""
    if planka_data_prep:
        planka_block = """
mkdir -p /mnt/nexus-data/planka/data
if [ "$(stat -c '%u:%g' /mnt/nexus-data/planka/data)" != "1000:1000" ]; then
  chown -R 1000:1000 /mnt/nexus-data/planka/data
fi
"""

    # Jupyter, Marimo and code-server keep the students' work in bind
    # mounts under /mnt/nexus-data so the R2 snapshot/restore cycle
    # covers it. See _render_notebook_prep for what each block does.
    jupyter_block = (
        _render_notebook_prep("/mnt/nexus-data/jupyter/work", "1000:100", "jupyter_jupyter-data")
        if jupyter_work_prep
        else ""
    )
    marimo_block = (
        _render_notebook_prep("/mnt/nexus-data/marimo/notebooks", "1000:1000", "marimo_marimo_data")
        if marimo_notebooks_prep
        else ""
    )
    code_server_block = (
        _render_notebook_prep(
            "/mnt/nexus-data/code-server/home", "1000:1000", "code-server_code-server-data"
        )
        if code_server_home_prep
        else ""
    )
    # Kestra's internal storage, backed up the same way. Kestra runs as
    # root, so the ownership step only ever finds work after something
    # outside the container wrote there.
    kestra_block = (
        _render_notebook_prep("/mnt/nexus-data/kestra/storage", "0:0", "kestra_kestra-data")
        if kestra_storage_prep
        else ""
    )

    metabase_block = ""
    if metabase_storage_prep:
        # Metabase runs as uid 2000 (since v0.46 official image) and
        # needs its data dir owned for the H2/DB + dashboards/questions
        # persistence (issue #528).
        #
        # The chown is guarded on the top-level dir's current owner
        # rather than running unconditionally: as Metabase state grows
        # (long-running classes can accumulate GB of H2/Lucene/cache
        # files), an unconditional `chown -R` would walk the entire
        # tree on every compose-up — measurable seconds added to deploy
        # time, plus needless I/O. The owner-check is O(1) and only
        # runs the recursive chown when we actually need to (first
        # spin-up after the bind-mount lands, or after a manual
        # ownership mishap).
        metabase_block = """
mkdir -p /mnt/nexus-data/metabase
if [ "$(stat -c '%u:%g' /mnt/nexus-data/metabase)" != "2000:2000" ]; then
  chown -R 2000:2000 /mnt/nexus-data/metabase
fi
"""

    data_dirs_block = "".join(
        _render_data_dir_prep(path, owner) for path, owner in data_dirs
    ) + "".join(
        _render_notebook_prep(path, owner, volume) for path, owner, volume in migrated_data_dirs
    )

    return f"""set -euo pipefail

STACKS_DIR={stacks_q}
GLOBAL_ENV={env_q}
PROC_DIR={proc_q}

# Source image-version pins so compose-up sees the right tags.
if [ -f "$GLOBAL_ENV" ]; then
    set -a
    # shellcheck disable=SC1090
    source "$GLOBAL_ENV"
    set +a
fi

PARENTS=({parents_q})
LEAVES=({leaves_q})
{ollama_internal_block}{dify_block}{metabase_block}{hedgedoc_block}{planka_block}{jupyter_block}{marimo_block}{code_server_block}{kestra_block}{data_dirs_block}
STARTED=0
FAILED=0
PIDS=()
NAMES=()
UP_NAMES=()

# Print where path $2 of a container ends up below its root $1. Symlinks on the
# way are followed inside that root: the kernel would follow an absolute one
# on the server instead.
path_in_container() {{
    local root=$1 rest=$2 at="" part link hops=0
    while [ -n "$rest" ]; do
        part=${{rest%%/*}}
        case "$rest" in */*) rest=${{rest#*/}} ;; *) rest="" ;; esac
        case "$part" in
            ""|.) continue ;;
            ..) at=${{at%/*}}; continue ;;
        esac
        if [ -L "$root$at/$part" ]; then
            hops=$((hops+1))
            [ "$hops" -le 40 ] || return 1
            link=$(readlink -- "$root$at/$part") || return 1
            case "$link" in /*) at="" ;; esac
            rest="$link${{rest:+/$rest}}"
        else
            at="$at/$part"
        fi
    done
    printf '%s\n' "$root$at"
}}

# Start one stack, then recreate the containers whose mounted files changed
# (#811). Arguments: the stack, then any `-f` options for compose.
#
# A bind mount of a single file holds on to the file it found when the
# container started. The sync replaces files instead of rewriting them, and
# `up -d` leaves a container alone whose definition did not change. So a
# container that lives through a redeploy goes on reading the old file, and
# nothing reports it. $PROC_DIR/<pid>/root is the container's own view of its
# files, so comparing against it finds exactly those containers. A file that
# was replaced by an identical one is not a reason to recreate anything.
#
# Only files are compared. A mounted directory always shows its current
# content.
#
# A file that cannot be compared fails the stack: the container may be reading
# an old copy, and a green deploy would hide that.
#
# Every failure is handled explicitly, because `set -e` does not apply inside
# a function whose status the caller tests.
up_stack() {{
    local name=$1 ids cid info pid now service mounts src dest seen rc changed state deadline
    local stale=() inits=()
    shift
    cd "$STACKS_DIR/$name" || return 1
    docker compose "$@" up -d --build 2>&1 || return
    # Without orphans: a container left behind by a removed service cannot be
    # recreated from the current compose file.
    if ! ids=$(docker compose "$@" ps -q --orphans=false); then
        echo "  ✗ $name: could not list its containers to check their mounted files"
        return 1
    fi
    for cid in $ids; do
        if ! info=$(docker inspect -f '{{{{.State.Pid}}}} {{{{index .Config.Labels "com.docker.compose.service"}}}}' "$cid" 2>/dev/null) \
           || ! mounts=$(docker inspect -f '{{{{range .Mounts}}}}{{{{if eq .Type "bind"}}}}{{{{.Source}}}}|{{{{.Destination}}}}{{{{println}}}}{{{{end}}}}{{{{end}}}}' "$cid" 2>/dev/null); then
            echo "  ✗ $name: could not inspect container $cid to check its mounted files"
            return 1
        fi
        read -r pid service <<< "$info"
        # Before the next line: between two attempts an init has no process.
        case "$service" in *-init) inits+=("$cid") ;; esac
        # 0: it has exited, a one-shot. Its next start reads the new file.
        [ "$pid" = "0" ] && continue
        changed=""
        # Every mount is checked before anything is recreated: compose creates
        # a directory where a mounted file is missing, and that would hide it.
        while IFS='|' read -r src dest; do
            case "$src" in "$STACKS_DIR/$name/"*) ;; *) continue ;; esac
            [ -d "$src" ] && continue
            if [ ! -e "$src" ]; then
                echo "  ✗ $name: ${{src#"$STACKS_DIR/$name/"}} is mounted into $service but missing on the server"
                return 1
            fi
            rc=0
            seen=$(path_in_container "$PROC_DIR/$pid/root" "$dest") || seen=""
            cmp -s -- "$src" "$seen" || rc=$?
            if [ "$rc" -gt 1 ]; then
                # The container may have stopped or restarted meanwhile. Then
                # its next start reads the current file.
                now=$(docker inspect -f '{{{{.State.Pid}}}}' "$cid" 2>/dev/null) || now=""
                [ -n "$now" ] && [ "$now" != "$pid" ] && continue
                echo "  ✗ $name: could not compare $dest in $service with the file on the server"
                return 1
            fi
            [ "$rc" -eq 0 ] && continue
            case "$service" in
                *-init)
                    # Interrupting a one-shot setup can leave it half done for
                    # good: openbao-init holds the only root token.
                    echo "  ⚠ $name: ${{src#"$STACKS_DIR/$name/"}} changed, but $service is still running and is left alone"
                    ;;
                *)
                    echo "  ↻ $name: ${{src#"$STACKS_DIR/$name/"}} changed, recreating $service"
                    changed=1
                    ;;
            esac
        done <<< "$mounts"
        [ -n "$changed" ] && stale+=("$service")
    done
    if [ "${{#stale[@]}}" -gt 0 ]; then
        # Not under a setup that is still at work on one of them, for the same
        # reason. How it ended does not matter here: it runs again below.
        deadline=$((SECONDS + {init_wait_s}))
        for cid in "${{inits[@]}}"; do
            while :; do
                if ! state=$(docker inspect -f '{{{{.State.Status}}}}' "$cid" 2>/dev/null); then
                    echo "  ✗ $name: could not inspect setup container $cid, so nothing was recreated"
                    return 1
                fi
                case "$state" in running|restarting) ;; *) break ;; esac
                if [ "$SECONDS" -ge "$deadline" ]; then
                    echo "  ✗ $name: a setup container is still $state after {init_wait_s}s, so nothing was recreated"
                    return 1
                fi
                sleep {init_poll_s}
            done
        done
        docker compose "$@" up -d --force-recreate --no-deps "${{stale[@]}}" 2>&1 || return
        # Once more for the whole stack: a one-shot setup may have finished
        # against the container just replaced. This starts it again, after
        # the health checks it depends on.
        docker compose "$@" up -d 2>&1 || return
    fi
}}

# 1. Start parent stacks (parallel — see docstring for why no barrier
#    between parents and leaves).
# A missing parent compose.yml is a real configuration error: a
# virtual service is enabled, its parent is implied, and the
# parent's compose.yml is missing — operators need to know. We
# unify the two tiers (parent + leaf) so both treat it as failed.
for svc in "${{PARENTS[@]}}"; do
    if [ -f "$STACKS_DIR/$svc/docker-compose.yml" ]; then
        up_stack "$svc" &
        PIDS+=($!)
        NAMES+=("$svc")
    else
        echo "  ⚠ docker-compose.yml missing for parent $svc" >&2
        FAILED=$((FAILED+1))
    fi
done

# 2. Start leaf stacks in parallel, applying firewall override if present.
for svc in "${{LEAVES[@]}}"; do
    if [ ! -f "$STACKS_DIR/$svc/docker-compose.yml" ]; then
        echo "  ⚠ docker-compose.yml missing for $svc" >&2
        FAILED=$((FAILED+1))
        continue
    fi
    if [ -f "$STACKS_DIR/$svc/docker-compose.firewall.yml" ]; then
        up_stack "$svc" -f docker-compose.yml -f docker-compose.firewall.yml &
    else
        up_stack "$svc" &
    fi
    PIDS+=($!)
    NAMES+=("$svc")
done

# 3. Wait for all PIDs, verify container is running for each.
for i in "${{!PIDS[@]}}"; do
    pid=${{PIDS[$i]}}
    name=${{NAMES[$i]}}
    if wait "$pid"; then
        # `grep -qFx -- "$name"` on the `docker ps --format '{{{{.Names}}}}'`
        # listing: -F treats $name as a fixed string (so a hypothetical
        # future stack name with regex metacharacters like `.`, `[`, `*`
        # can't false-match), -x requires the entire line to match, and
        # `--` terminates options so a name starting with `-` doesn't get
        # parsed as a flag. Equivalent semantic to `^name$` regex but safe
        # for arbitrary inputs. Verified by R4 exec'd-bash test against
        # substring-trap + regex-meta inputs.
        #
        # The listing is captured first and matched from a here-string.
        # Piped straight into `grep -q` under pipefail, docker ps can die
        # of SIGPIPE once grep has its match, and a running container
        # would be counted as failed (#883). A failing `docker ps` still
        # counts as not running, as before.
        if RUNNING=$(docker ps --format '{{{{.Names}}}}') \
           && grep -qFx -- "$name" <<< "$RUNNING"; then
            STARTED=$((STARTED+1))
            UP_NAMES+=("$name")
            echo "  ✓ $name started and running"
        else
            FAILED=$((FAILED+1))
            echo "  ✗ $name compose up succeeded but container not in 'docker ps'" >&2
        fi
    else
        rc=$?
        FAILED=$((FAILED+1))
        echo "  ✗ $name compose up failed (rc=$rc)" >&2
    fi
done

# 4. One-shot init containers (#976). A stack's `<service>-init` container
#    does its auto-setup (an admin account, a bucket, a namespace) and exits.
#    Where nothing `depends_on` it with service_completed_successfully, a
#    failing init left the main container running and the stack green while
#    the credentials in Infisical matched no account. `up -d` returns before
#    an init has finished, so wait for each one (bounded) and count the
#    stack as failed if it exits non-zero, gives up its restarts, or is
#    still running at the deadline.
INIT_DEADLINE=$((SECONDS + {init_wait_s}))
for name in "${{UP_NAMES[@]}}"; do
    # The services come from the stack's current compose file, so a
    # container left behind by a renamed or removed service (an orphan,
    # which `docker compose ps` also lists) is not taken for this stack's
    # init. A lookup that fails counts as a failed stack: an init nobody
    # could look at is not one that succeeded.
    stack_failed=""
    INIT_IDS=""
    if ! INIT_SERVICES=$(cd "$STACKS_DIR/$name" && docker compose config --services); then
        stack_failed="could not list its services to find init containers"
    else
        for svc in $INIT_SERVICES; do
            case "$svc" in *-init) ;; *) continue ;; esac
            if ! ids=$(cd "$STACKS_DIR/$name" && docker compose ps -a -q "$svc"); then
                stack_failed="could not look up its $svc container"
                break
            fi
            INIT_IDS="$INIT_IDS $ids"
        done
    fi
    for cid in $INIT_IDS; do
        while :; do
            if ! INFO=$(docker inspect -f '{{{{.Name}}}} {{{{.State.Status}}}} {{{{.State.ExitCode}}}} {{{{.RestartCount}}}} {{{{.HostConfig.RestartPolicy.Name}}}} {{{{.HostConfig.RestartPolicy.MaximumRetryCount}}}}' "$cid" 2>/dev/null); then
                stack_failed="init container $cid could not be inspected"
                break
            fi
            read -r cname cstatus ccode crestarts cpolicy cmax <<< "$INFO"
            cname=${{cname#/}}
            if [ "$cstatus" = "exited" ] && [ "$ccode" = "0" ]; then
                break
            fi
            if [ "$cstatus" = "exited" ] || [ "$cstatus" = "dead" ]; then
                # on-failure:N restarts it; only the last exit is final.
                # on-failure without a limit reports a maximum of 0 and
                # restarts without end, so only the deadline settles it.
                if [ "$cpolicy" != "on-failure" ] || {{ [ "$cmax" -gt 0 ] && [ "$crestarts" -ge "$cmax" ]; }}; then
                    stack_failed="$cname exited with $ccode; see docker logs $cname"
                    break
                fi
            fi
            if [ "$SECONDS" -ge "$INIT_DEADLINE" ]; then
                stack_failed="$cname still $cstatus after {init_wait_s}s; see docker logs $cname"
                break
            fi
            sleep {init_poll_s}
        done
        if [ -n "$stack_failed" ]; then
            break
        fi
    done
    if [ -n "$stack_failed" ]; then
        STARTED=$((STARTED-1))
        FAILED=$((FAILED+1))
        echo "  ✗ $name init failed: $stack_failed" >&2
    fi
done

echo "RESULT started=$STARTED failed=$FAILED"
"""


def parse_result(stdout: str) -> ComposeUpResult | None:
    """Extract the ``RESULT`` line from remote stdout.

    Returns None if no parseable RESULT line — caller (CLI) maps that
    to the same hard-failure path missing-stdin would.
    """
    match = _RESULT_PATTERN.search(stdout)
    if match is None:
        return None
    g = match.groupdict()
    return ComposeUpResult(started=int(g["started"]), failed=int(g["failed"]))


# ---------------------------------------------------------------------------
# End-to-end orchestration
# ---------------------------------------------------------------------------


ScriptRunner = Callable[[str], subprocess.CompletedProcess[str]]


def run_compose_up(
    enabled: list[str],
    *,
    host: str = "nexus",
    dify_storage_prep: bool | None = None,
    metabase_storage_prep: bool | None = None,
    ollama_internal_network_prep: bool | None = None,
    hedgedoc_uploads_prep: bool | None = None,
    planka_data_prep: bool | None = None,
    jupyter_work_prep: bool | None = None,
    marimo_notebooks_prep: bool | None = None,
    code_server_home_prep: bool | None = None,
    kestra_storage_prep: bool | None = None,
    script_runner: ScriptRunner | None = None,
) -> ComposeUpResult:
    """Render → exec → parse.

    ``dify_storage_prep`` / ``metabase_storage_prep`` default to True
    iff the corresponding service is in ``enabled`` — caller can
    override (tests pass False to skip the mkdir/chown block,
    production lets the default fire). Both stacks bind-mount onto
    ``/mnt/nexus-data/``; the bind-mount itself is ephemeral host
    storage (post-RFC-0001 there's no Hetzner block volume), but
    the paths are registered in ``s3_restore.standard_targets`` so
    the R2 snapshot/restore cycle preserves the content across
    teardowns. The mkdir/chown prep here only handles the on-host
    ownership the container UIDs (1001 for Dify, 2000 for Metabase)
    need before the daemon writes — actual persistence is the R2
    snapshot/restore mechanism, not the bind-mount itself.

    ``host`` selects which ssh-config alias the remote script runs
    against. Defaults to ``"nexus"`` for back-compat with existing
    callers; orchestrator passes its ``self.ssh_host`` so a non-default
    ``SSH_HOST_ALIAS`` reaches every phase uniformly (PR #532 R2 #2).

    Returns ``ComposeUpResult(started=0, failed=len(enabled))`` if the
    remote script produced no parseable RESULT line — same defensive
    parse pattern as seeder.py / secret_sync.py.

    ``script_runner`` is a dependency-injection seam for tests;
    production callers leave it None.
    """
    parents, leaves = expand_targets(enabled)
    actual_dify = dify_storage_prep if dify_storage_prep is not None else "dify" in enabled
    actual_metabase = (
        metabase_storage_prep if metabase_storage_prep is not None else "metabase" in enabled
    )
    actual_ollama_internal = (
        ollama_internal_network_prep
        if ollama_internal_network_prep is not None
        else any(svc in enabled for svc in _OLLAMA_CLIENTS)
    )
    actual_hedgedoc = (
        hedgedoc_uploads_prep if hedgedoc_uploads_prep is not None else "hedgedoc" in enabled
    )
    actual_planka = planka_data_prep if planka_data_prep is not None else "planka" in enabled
    actual_jupyter = jupyter_work_prep if jupyter_work_prep is not None else "jupyter" in enabled
    actual_marimo = (
        marimo_notebooks_prep if marimo_notebooks_prep is not None else "marimo" in enabled
    )
    actual_code_server = (
        code_server_home_prep if code_server_home_prep is not None else "code-server" in enabled
    )
    actual_kestra = kestra_storage_prep if kestra_storage_prep is not None else "kestra" in enabled

    script = render_remote_script(
        parents=parents,
        leaves=leaves,
        data_dirs=tuple(spec for svc, spec in _DATA_DIRS.items() if svc in enabled),
        migrated_data_dirs=tuple(
            spec for svc, spec in _MIGRATED_DATA_DIRS.items() if svc in enabled
        ),
        dify_storage_prep=actual_dify,
        metabase_storage_prep=actual_metabase,
        ollama_internal_network_prep=actual_ollama_internal,
        hedgedoc_uploads_prep=actual_hedgedoc,
        planka_data_prep=actual_planka,
        jupyter_work_prep=actual_jupyter,
        marimo_notebooks_prep=actual_marimo,
        code_server_home_prep=actual_code_server,
        kestra_storage_prep=actual_kestra,
    )

    # Detached: compose-up builds images and pulls for minutes, and its SSH
    # session has dropped in mid-build while the server carried on (#972).
    run_script = script_runner or (lambda s: _remote.ssh_run_script(s, host=host, detached=True))
    completed = run_script(script)

    # Forward remote per-service ✓/✗ + warnings to local stderr (Modul-1.2
    # Round-4 pattern). The RESULT wire-format line is stripped.
    for line in completed.stdout.splitlines():
        if not line.startswith("RESULT "):
            sys.stderr.write(line + "\n")

    result = parse_result(completed.stdout)
    if result is None:
        # No RESULT — count every requested service as failed (mirrors
        # seeder.py's assumption that none of them landed).
        return ComposeUpResult(started=0, failed=len(parents) + len(leaves))
    return result
