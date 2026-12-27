"""Pipeline-side orchestration for S3 spinup-restore + teardown-
snapshot (RFC 0001 PR-2 + PR-4).

This module is the *caller* of the pure-rendering functions in
:mod:`nexus_deploy.s3_persistence`. The split mirrors the
``setup.py`` pattern: ``s3_persistence.py`` produces bash strings,
``s3_restore.py`` reads environment / config, builds the target
lists, and ships the rendered scripts to the remote via
:class:`SSHClient`. Two directions live here:

* **spinup-restore** (:func:`restore_from_s3`) — pulls the latest
  snapshot from R2 onto the server's local SSD right after
  bootstrap, before docker compose comes up.
* **teardown-snapshot** (:func:`snapshot_to_s3`) — pushes the
  current state to R2 right before ``tofu destroy``, with the
  atomic verify-before-destroy contract from RFC 0001 §"Atomicity
  guarantees".

The module name predates the snapshot side; it's kept for stable
imports (4 call sites today). Both directions share env-var
parsing, feature-flag gating, and the canonical target list.

Public surface:

* :class:`S3RestoreSkipped` / :class:`S3RestoreApplied` — outcome
  marker classes returned by :func:`restore_from_s3`. Tests assert
  on the type; pipeline.py branches on ``isinstance()`` and reads
  ``reason`` (Skipped) or ``snapshot_timestamp`` (Applied) for
  the one-line stderr summary.
* :func:`build_endpoint_from_env` — read the five required env
  vars (three ``PERSISTENCE_S3_*`` — endpoint, region, bucket —
  plus the project-wide ``R2_ACCESS_KEY_ID`` and
  ``R2_SECRET_ACCESS_KEY``), return a populated
  :class:`S3Endpoint`. Returns ``None`` when any of them is
  unset — the caller treats that as "S3 persistence not
  configured on this stack, skip the phase."
* :func:`standard_targets` — produces the canonical tuple of
  postgres + rsync targets for the two stacks we persist
  (Gitea + Dify). Hard-coded for v1.0 because those are the only
  stacks with persistent data on the volume; a future
  per-stack config registry can replace this if other stacks
  start carrying state.
* :func:`restore_from_s3` — the orchestration entry point.
  Render rclone config + restore script via
  :mod:`s3_persistence`, ship them through ``ssh.run_script``,
  return a typed result.

Feature flag: this whole module is a *no-op* if
``NEXUS_S3_PERSISTENCE`` is not set to ``true`` in the spinup
environment. That keeps the existing volume-mount path
unchanged for stacks that haven't migrated yet (RFC Phase A:
prepare without breaking changes). The flip happens per-stack
during Phase B/C of the rollout — see RFC 0001 phased-rollout
plan.

Why a flag rather than presence-of-env-vars detection: a stack
mid-migration may have the PERSISTENCE_S3_* env vars populated
*before* its volume data has been evacuated to S3. Silently
flipping to the S3 path on env-presence would cause the first
post-flag spinup to come up with empty data dirs and the
existing volume detached + ignored. The explicit
``NEXUS_S3_PERSISTENCE=true`` flag forces an operator-aware
flip per stack.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import re
import shlex
import sys
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Literal

from nexus_deploy import s3_persistence as _s3
from nexus_deploy.ssh import SSHClient

# ---------------------------------------------------------------------------
# Feature-flag env var name
# ---------------------------------------------------------------------------

FEATURE_FLAG_ENV = "NEXUS_S3_PERSISTENCE"
"""Stack-level toggle. Must be exactly ``"true"`` (lowercase) to
enable the new S3-restore path. Any other value (unset, empty,
``"false"``, ``"True"`` with capital T) keeps the old
volume-mount path in pipeline.py. Strict matching is deliberate:
operators set this via GitHub Actions repo-variables where
shell-style truthy-coercion would hide configuration mistakes."""


# ---------------------------------------------------------------------------
# Outcome marker classes — pipeline.py branches on isinstance()
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class S3RestoreSkipped:
    """Restore was a no-op. ``reason`` is operator-facing: one of
    ``"feature_flag_off"``, ``"no_endpoint_env"``,
    ``"fresh_start_empty_s3"``, ``"all_databases_restored"``. The
    first two are configuration states (no S3 path taken at all).
    The third means the path was taken but S3 had nothing to
    restore — first-ever spinup of a freshly-provisioned bucket.
    The fourth means every database already carries its marker on
    this disk, so R2 was not contacted at all (#931). All four are
    success cases from pipeline.py's perspective."""

    reason: Literal[
        "feature_flag_off",
        "no_endpoint_env",
        "fresh_start_empty_s3",
        "all_databases_restored",
    ]


@dataclasses.dataclass(frozen=True)
class S3RestoreApplied:
    """Restore ran end-to-end. ``snapshot_timestamp`` is the value
    of ``snapshots/latest.txt`` that was applied (operator can
    grep for it in the S3 bucket to find the matching
    ``snapshots/<timestamp>/`` subtree). Used by pipeline.py to
    emit a one-line summary to stderr after the phase."""

    snapshot_timestamp: str


@dataclasses.dataclass(frozen=True)
class S3SnapshotSkipped:
    """Snapshot was a no-op. ``reason`` is operator-facing:

    * ``"feature_flag_off"`` — stack hasn't opted in to S3
      persistence. Teardown proceeds safely (legacy volume path
      keeps the data on the Hetzner volume across teardowns).
      CLI rc=0.
    * ``"no_endpoint_env"`` — opted in but credentials missing.
      **Teardown MUST abort**: an unverified snapshot followed
      by ``tofu destroy`` would lose the only copy of student
      state. CLI rc=2 enforces this. The :func:`snapshot_to_s3`
      caller has already written an operator-actionable
      ``Refusing to teardown`` line to stderr listing the
      missing env vars.
    * ``"no_state_to_snapshot"`` — opted in, credentials present,
      but ``tofu state list`` reports ``No state file was found!``
      (i.e. ``tofu apply`` never ran against ``tofu/stack``). This
      is the partially-deployed-fork case from issue #564: the
      Spin-Up workflow failed BEFORE any stack resources were
      provisioned (e.g. Hetzner capacity selection aborted), so
      there is literally nothing on the server to snapshot. A
      legitimate no-op; teardown proceeds (the subsequent ``tofu
      destroy`` will also be a no-op against the empty state) and
      operators can recover without needing ``destroy-all`` to
      wipe the whole fork. CLI rc=0. NOTE: This is *narrowly*
      matched on the ``"No state file was found"`` substring from
      ``diagnose_state()`` — any other state-list failure (binary
      missing, R2 backend timeout, auth error) still raises
      ``PipelineError`` and aborts the teardown.
    * ``"no_snapshot_source"`` — opted in, credentials present,
      ``tofu state list`` works, but the ``ssh_service_token``
      output (sourced from
      ``cloudflare_zero_trust_access_service_token.ssh``) is missing
      from the state AND ``hcloud_server.main`` is NOT in state
      either (verified explicitly to rule out the dangerous "server
      has data but we can't SSH" case). This is the
      partial-state-without-server case observed mid-2026-05: a
      scheduled teardown runs against a fork where setup ran (so
      ``tofu/stack`` has SOME state — typically only the
      Cloudflare-side resources the orchestrator created before
      failing, e.g. ``cloudflare_zero_trust_tunnel_cloudflared.main``
      or ``cloudflare_record.*``) but the actual Hetzner server +
      the CF Access service-token resource never got applied. The
      R2 state bucket and Cloudflare KV namespace are NOT in this
      state (they live in ``tofu/control-plane``). Without a server
      there is nothing to snapshot. The subsequent ``tofu destroy``
      still runs and reaps whatever stack-side partial Cloudflare
      resources ARE in state. CLI rc=0 so the scheduled teardown
      doesn't leave a daily red workflow run for stacks that never
      went live."""

    reason: Literal[
        "feature_flag_off",
        "no_endpoint_env",
        "no_state_to_snapshot",
        "no_snapshot_source",
    ]


@dataclasses.dataclass(frozen=True)
class S3SnapshotApplied:
    """Snapshot was written and verified end-to-end. ``timestamp``
    is the ISO-8601 directory under ``snapshots/`` that the
    rendered bash uploaded into AND pointed ``snapshots/latest.txt``
    at. The CLI handler prints this on success so an operator can
    correlate the teardown log line with the matching S3 object
    tree.

    Returning this class is the explicit "verified, safe to
    proceed with tofu destroy" signal from the orchestration
    side. Any non-zero rc from the rendered bash raises
    ``CalledProcessError`` instead; the snapshot's atomicity
    contract (RFC 0001) means a half-uploaded snapshot must
    block the destroy, not signal success."""

    timestamp: str


# ---------------------------------------------------------------------------
# Env-var parsing
# ---------------------------------------------------------------------------

# Names of the env vars we read. Match the keys that
# ``scripts/init-s3-bucket.sh`` writes into Infisical (under the
# ``/persistence/<stack-slug>`` path), and that spin-up.yml
# subsequently exports into the runner environment. The R2 access
# credentials are reused project-wide (from
# ``scripts/init-r2-state.sh``) so they use the existing names.

# These constants hold the NAMES of the environment variables we read —
# never their values. The strings ``"R2_ACCESS_KEY_ID"`` and
# ``"R2_SECRET_ACCESS_KEY"`` are configuration metadata; the actual
# secret material is whatever the operator (or Infisical) sets those
# env vars *to*. Renaming the constants with a ``_NAME`` suffix makes
# the safety property explicit at every call site and silences the
# CodeQL ``py/clear-text-logging-sensitive-data`` taint-tracker, which
# otherwise flags any log line that mentions a constant containing
# "secret" or "access_key" even when the logged value is just the
# name itself.
_ENV_ENDPOINT_NAME = "PERSISTENCE_S3_ENDPOINT"
_ENV_REGION_NAME = "PERSISTENCE_S3_REGION"
_ENV_BUCKET_NAME = "PERSISTENCE_S3_BUCKET"
_ENV_ACCESS_KEY_NAME = "R2_ACCESS_KEY_ID"
_ENV_SECRET_KEY_NAME = "R2_SECRET_ACCESS_KEY"  # noqa: S105 — env-var *name*, not a secret value

_REQUIRED_ENV_VAR_NAMES = (
    _ENV_ENDPOINT_NAME,
    _ENV_REGION_NAME,
    _ENV_BUCKET_NAME,
    _ENV_ACCESS_KEY_NAME,
    _ENV_SECRET_KEY_NAME,
)


def build_endpoint_from_env(env: dict[str, str] | None = None) -> _s3.S3Endpoint | None:
    """Build a :class:`S3Endpoint` from the five required env vars.

    Three are persistence-bucket coords (``PERSISTENCE_S3_ENDPOINT``,
    ``PERSISTENCE_S3_REGION``, ``PERSISTENCE_S3_BUCKET``); the other
    two are the project-wide R2 access credentials reused from
    ``init-r2-state.sh`` (``R2_ACCESS_KEY_ID``,
    ``R2_SECRET_ACCESS_KEY``).

    Returns ``None`` if any of them is missing — the caller treats
    that as "no S3 persistence configured for this stack, fall back
    to the volume-mount path." Strict all-or-nothing because a
    partially-populated config (e.g. bucket name set but credentials
    missing) almost certainly indicates a misconfigured Infisical
    secret push, and silently picking up some env vars + ignoring
    others would mask that.

    Charset validation happens inside the :class:`S3Endpoint`
    constructor — any bad value raises
    :class:`s3_persistence.S3PersistenceError` with a message that
    names the offending field.

    The ``env`` parameter is for testability — production callers
    pass ``None`` (read os.environ); tests inject a fixture dict.
    """
    source = env if env is not None else os.environ
    if any(name not in source or not source[name] for name in _REQUIRED_ENV_VAR_NAMES):
        return None
    return _s3.S3Endpoint(
        endpoint=source[_ENV_ENDPOINT_NAME],
        region=source[_ENV_REGION_NAME],
        access_key=source[_ENV_ACCESS_KEY_NAME],
        secret_key=source[_ENV_SECRET_KEY_NAME],
        bucket=source[_ENV_BUCKET_NAME],
    )


def is_enabled(env: dict[str, str] | None = None) -> bool:
    """Return True iff the feature flag is set to exactly ``"true"``.

    The strict comparison is intentional — see :data:`FEATURE_FLAG_ENV`
    docstring. ``"1"``, ``"yes"``, ``"True"``, ``"TRUE"`` all return
    ``False`` so operators get a clean error from pipeline.py rather
    than a silently-half-enabled state.
    """
    source = env if env is not None else os.environ
    return source.get(FEATURE_FLAG_ENV, "") == "true"


# ---------------------------------------------------------------------------
# Canonical target list for v1.0
# ---------------------------------------------------------------------------


def standard_targets() -> tuple[tuple[_s3.PostgresDumpTarget, ...], tuple[_s3.RsyncTarget, ...]]:
    """Return the (postgres, rsync) target tuples for the stacks whose
    state survives a rebuild teardown.

    The tuples below are the authoritative list; the mappings described
    further down cover only the first stacks added. Today they hold
    Postgres dumps for Gitea, Dify, HedgeDoc, Planka, Forgejo, the shared
    Postgres, Unity Catalog, Lakekeeper, MLflow, Kestra and Apicurio, and
    filesystem trees for Gitea, Forgejo, Dify, Metabase, HedgeDoc, Planka, DuckDB,
    Langflow, Label Studio, Memgraph, Open WebUI, Flowise, Open Notebook, NiFi,
    Hop, StarRocks, the notebook stacks (Jupyter,
    Marimo, code-server) and Kestra's internal storage.

    Hard-coded because:
    1. Stateful stacks are explicitly opted in here. Adding a stack
       to the list is the SINGLE source-of-truth change that wires
       both snapshot (teardown) and restore (spin-up) for that stack.
       Skipping this step means the stack's bind-mount under
       ``/mnt/nexus-data/<stack>/`` is purely ephemeral — present
       across container restarts on the same VM, gone the moment
       ``tofu destroy`` re-creates the host.
    2. The mappings are user-name / database-name pairs from the
       respective ``docker-compose.yml`` files. Hardcoding here is
       defended by the unit tests, which assert those mappings stay
       in sync with the compose files; a docs-comment near the
       fixture would drift, the test won't.
    3. A future per-stack registry (services.yaml extension, or a
       dedicated config table) can replace this single function
       without touching any caller — :func:`restore_from_s3` only
       sees the returned tuples.

    Mappings (verified against the respective ``docker-compose.yml``
    files at PR-2 time):

    * Gitea container ``gitea-db`` — database ``gitea``, role
      ``nexus-gitea`` (``stacks/gitea/docker-compose.yml`` line 67).
    * Dify container ``dify-db`` — database ``dify``, role
      ``nexus-dify`` (``stacks/dify/docker-compose.yml`` line 180).
    * Metabase — NO PostgresDumpTarget (the OSS image uses an
      internal H2 database, which ``MB_DB_FILE`` in its compose
      file puts under ``/metabase-data``, captured
      via the filesystem rsync below; switching to external Postgres
      would mean adding a ``MB_DB_TYPE=postgres`` env + a sidecar
      DB + a PostgresDumpTarget here).

    Local paths land at **``/mnt/nexus-data/...``** — that's
    where the actual docker-compose bind-mounts live (see
    ``stacks/gitea/docker-compose.yml:45``,
    ``stacks/dify/docker-compose.yml:84``, and
    ``stacks/metabase/docker-compose.yml`` for the canonical
    references). An earlier draft of this function restored to
    ``/var/lib/nexus-data/...``, which would have landed the
    snapshot in a directory NO container ever sees — restore
    would appear to succeed but Gitea/Dify/Metabase would come up empty.

    S3-side layout: ``snapshots/<timestamp>/gitea/{repos,lfs}/`` and
    ``snapshots/<timestamp>/dify/{storage,weaviate,plugins}/`` follow
    RFC 0001 §"Storage layout"; ``snapshots/<timestamp>/metabase/data/``
    extends the same convention for the metabase-data target added in
    issue #528. The RFC document itself still describes only the two
    original stacks — when the next storage-layout RFC revision lands,
    add Metabase to the diagram so the canonical reference stays in
    sync.
    ``db/`` and ``redis/`` deliberately NOT in the rsync list —
    Postgres state goes through ``pg_dump`` separately, Redis is
    regeneratable on container start.
    """
    postgres = (
        _s3.PostgresDumpTarget(container="gitea-db", database="gitea", user="nexus-gitea"),
        _s3.PostgresDumpTarget(container="dify-db", database="dify", user="nexus-dify"),
        _s3.PostgresDumpTarget(container="hedgedoc-db", database="hedgedoc", user="nexus-hedgedoc"),
        _s3.PostgresDumpTarget(container="planka-db", database="planka", user="nexus-planka"),
        _s3.PostgresDumpTarget(container="flowise-db", database="flowise", user="nexus-flowise"),
        # Forgejo. Added when Forgejo became a core service: it is now
        # deployed on every stack, and under the default `rebuild`
        # lifecycle an unlisted stack's bind mounts are destroyed with
        # the server. A git forge that silently loses its repositories
        # on a scheduled teardown is not a git forge.
        _s3.PostgresDumpTarget(container="forgejo-db", database="forgejo", user="nexus-forgejo"),
        # The shared PostgreSQL stack. Unlike every other entry here this
        # one holds no service's own state -- it is the instance users
        # reach directly, and the only Postgres on `app-network`: notebooks,
        # Adminer, CloudBeaver, pgAdmin, Evidence and PostgREST all connect
        # to it, and `nexus-postgres` owns it, so anything created there is
        # a person's own work rather than an application's.
        #
        # That is exactly why it belongs in this list. The other twenty-one
        # databases are recreated from their application's migrations on
        # every spin-up; a table someone wrote by hand is not. Without this
        # target, a scheduled teardown silently discarded it -- the failure
        # mode being that nothing reports an error, the stack comes back,
        # and the data is simply gone.
        _s3.PostgresDumpTarget(container="postgres", database="postgres", user="nexus-postgres"),
        # Unity Catalog's metastore. Listed for a reason the other entries
        # do not have: the catalog is only half the state. The table DATA
        # lives in Cloudflare R2 and survives a rebuild teardown on its own,
        # so without this dump the objects would come back while the catalog
        # pointing at them would not -- Delta files sitting in a bucket that
        # nothing knows how to name. Restoring both is what makes
        # `SELECT * FROM unity.<schema>.<table>` work after a spin-up
        # without re-registering anything.
        _s3.PostgresDumpTarget(
            container="unity-catalog-db",
            database="unitycatalog",
            user="nexus-unitycatalog",
        ),
        # Lakekeeper's Iceberg catalogue, for exactly the reason above. The
        # Parquet and metadata files live in R2 under the `lakekeeper/` prefix
        # and come back on their own; this database holds the warehouse, the
        # namespaces and the table pointers that give them names. Restoring
        # only one half leaves either unreadable files or an empty catalogue.
        #
        # It also carries the warehouse's stored R2 credentials, encrypted
        # with LAKEKEEPER__PG_ENCRYPTION_KEY. That key is the Lakekeeper DB
        # password, which Tofu keeps in state across a teardown, so a restored
        # dump still decrypts.
        _s3.PostgresDumpTarget(
            container="lakekeeper-db",
            database="lakekeeper",
            user="nexus-lakekeeper",
        ),
        # MLflow's run metadata: experiments, params, metrics and the model
        # registry. The artifacts live in R2 under the `mlflow/` prefix and
        # return on their own; this database is what gives them names and
        # tells you which run produced which file. Restoring only one half
        # leaves either orphaned objects or an empty experiment list.
        _s3.PostgresDumpTarget(
            container="mlflow-db",
            database="mlflow",
            user="nexus-mlflow",
        ),
        # Kestra's repository and queue: flows, executions, logs and
        # triggers. Flows from the workspace repo come back on their
        # own through system.flow-sync; a flow written in the UI exists
        # only here. Kestra is stopped while the restore replaces it: it is
        # already running on the empty database by then, would write into
        # the half-restored one, and holds flow and trigger state in memory.
        _s3.PostgresDumpTarget(
            container="kestra-postgres",
            database="kestra",
            user="nexus-kestra",
            stop_during_restore=("kestra",),
        ),
        # Apicurio's registry: schemas, API documents, their versions and
        # compatibility rules. Somebody registered each of them, and no
        # migration recreates one. A producer pinned to version 3 of a
        # schema needs that version back. Apicurio is stopped while the
        # restore replaces the database, for the same reason as Kestra.
        _s3.PostgresDumpTarget(
            container="apicurio-db",
            database="apicurio",
            user="nexus-apicurio",
            stop_during_restore=("apicurio",),
        ),
    )
    rsync = (
        _s3.RsyncTarget(
            name="gitea-repos",
            local_path="/mnt/nexus-data/gitea/repos",
            s3_subpath="gitea/repos",
            git_repos=True,
        ),
        _s3.RsyncTarget(
            name="gitea-lfs",
            local_path="/mnt/nexus-data/gitea/lfs",
            s3_subpath="gitea/lfs",
        ),
        _s3.RsyncTarget(
            name="forgejo-repos",
            local_path="/mnt/nexus-data/forgejo/repos",
            s3_subpath="forgejo/repos",
            git_repos=True,
        ),
        _s3.RsyncTarget(
            name="forgejo-lfs",
            local_path="/mnt/nexus-data/forgejo/lfs",
            s3_subpath="forgejo/lfs",
        ),
        _s3.RsyncTarget(
            name="dify-storage",
            local_path="/mnt/nexus-data/dify/storage",
            s3_subpath="dify/storage",
        ),
        _s3.RsyncTarget(
            name="dify-weaviate",
            local_path="/mnt/nexus-data/dify/weaviate",
            s3_subpath="dify/weaviate",
        ),
        _s3.RsyncTarget(
            name="dify-plugins",
            local_path="/mnt/nexus-data/dify/plugins",
            s3_subpath="dify/plugins",
        ),
        # Metabase: H2/Lucene/dashboards + everything user-created
        # under /metabase-data. Single rsync target — no separate
        # PostgresDumpTarget needed for the OSS image. Issue #528.
        _s3.RsyncTarget(
            name="metabase-data",
            local_path="/mnt/nexus-data/metabase",
            s3_subpath="metabase/data",
        ),
        # HedgeDoc: user-uploaded images (Markdown attachments).
        # The Postgres state goes through the PostgresDumpTarget
        # above; this rsync target captures the binary uploads that
        # live outside the DB. Bind-mount path chowned to 10000:10000
        # (the in-container hedgedoc user) by compose_runner's
        # hedgedoc_uploads_prep block. Issue #618.
        _s3.RsyncTarget(
            name="hedgedoc-uploads",
            local_path="/mnt/nexus-data/hedgedoc/uploads",
            s3_subpath="hedgedoc/uploads",
        ),
        _s3.RsyncTarget(
            name="planka-data",
            local_path="/mnt/nexus-data/planka/data",
            s3_subpath="planka/data",
        ),
        # DuckDB: the served database file, its WAL, the downloaded
        # extensions (HOME=/data) and the spill directory. Not a
        # PostgresDumpTarget because there is no dump step to run: the
        # stack is stopped first, and a closed database file plus its WAL
        # is a consistent copy on its own.
        _s3.RsyncTarget(
            name="duckdb-data",
            local_path="/mnt/nexus-data/duckdb",
            s3_subpath="duckdb/data",
        ),
        # Langflow and Label Studio keep everything in SQLite plus files
        # in one directory, and Memgraph its snapshots and write-ahead log.
        # Each is stopped first (see the stop list), so the SQLite files
        # and the WAL are closed when rclone reads them. Memgraph writes a
        # snapshot on exit by default, so a stopped Memgraph leaves the
        # whole graph on disk.
        _s3.RsyncTarget(
            name="langflow-data",
            local_path="/mnt/nexus-data/langflow",
            s3_subpath="langflow/data",
        ),
        _s3.RsyncTarget(
            name="label-studio-data",
            local_path="/mnt/nexus-data/label-studio",
            s3_subpath="label-studio/data",
        ),
        _s3.RsyncTarget(
            name="memgraph-data",
            local_path="/mnt/nexus-data/memgraph",
            s3_subpath="memgraph/data",
        ),
        # Open WebUI (ollama stack): chats, uploads and its SQLite database.
        # The downloaded Ollama models are deliberately not covered: they
        # are gigabytes that `ollama pull` reproduces.
        _s3.RsyncTarget(
            name="open-webui-data",
            local_path="/mnt/nexus-data/open-webui",
            # Under the stack's name, which is how the stop list and the
            # tests pair a target with the compose file stopped for it.
            s3_subpath="ollama/open-webui",
        ),
        # Flowise: the credential encryption key, the generated JWT and
        # session secrets, uploads and logs. Its flows are in the database
        # dump above; the two belong together.
        _s3.RsyncTarget(
            name="flowise-data",
            local_path="/mnt/nexus-data/flowise",
            s3_subpath="flowise/data",
        ),
        # Open Notebook: SurrealDB's RocksDB files and the app's uploads,
        # one directory each under the same root. Stopped first, so
        # RocksDB is closed when rclone reads it.
        _s3.RsyncTarget(
            name="open-notebook-data",
            local_path="/mnt/nexus-data/open-notebook",
            s3_subpath="open-notebook/data",
        ),
        # NiFi: the flow (flow.json.gz) and its archive. The repositories
        # for data in flight stay in the container on purpose.
        _s3.RsyncTarget(
            name="nifi-flow",
            local_path="/mnt/nexus-data/nifi",
            s3_subpath="nifi/flow",
        ),
        # Apache Hop: the `nexus` project -- pipelines, workflows and
        # project metadata.
        _s3.RsyncTarget(
            name="hop-project",
            local_path="/mnt/nexus-data/hop",
            s3_subpath="hop/project",
        ),
        # StarRocks: FE metadata and BE storage, both from one stopped
        # container, so the two match when restored.
        _s3.RsyncTarget(
            name="starrocks-data",
            local_path="/mnt/nexus-data/starrocks",
            s3_subpath="starrocks/data",
        ),
        # The notebook stacks: what students write in a course. Before
        # these entries a rebuild teardown discarded every notebook
        # that had not been pushed to Forgejo. Each is the bind mount
        # its compose file declares; the Jupyter and Marimo targets
        # also hold the workspace repo clone, unpushed commits included.
        # code-server's is the whole home (settings, extensions, files
        # outside the repo), so it is the largest of the three.
        _s3.RsyncTarget(
            name="jupyter-work",
            local_path="/mnt/nexus-data/jupyter/work",
            s3_subpath="jupyter/work",
        ),
        _s3.RsyncTarget(
            name="marimo-notebooks",
            local_path="/mnt/nexus-data/marimo/notebooks",
            s3_subpath="marimo/notebooks",
        ),
        _s3.RsyncTarget(
            name="code-server-home",
            local_path="/mnt/nexus-data/code-server/home",
            s3_subpath="code-server/home",
            # The entrypoint writes the Forgejo password into ~/.netrc
            # in plaintext and rewrites it on every start, so it must
            # not reach R2 and nothing is lost by leaving it out.
            excludes=("/.netrc",),
        ),
        # Kestra's internal storage: namespace files written in the UI's
        # editor and execution outputs. The database above names them;
        # without this half an execution's outputs and the namespace
        # files a flow reads would be missing.
        _s3.RsyncTarget(
            name="kestra-storage",
            local_path="/mnt/nexus-data/kestra/storage",
            s3_subpath="kestra/storage",
        ),
    )
    return postgres, rsync


# ---------------------------------------------------------------------------
# Combined-script render (rclone config + restore body in one bash)
# ---------------------------------------------------------------------------


def render_combined_restore_script(
    *,
    endpoint: _s3.S3Endpoint,
    postgres_targets: tuple[_s3.PostgresDumpTarget, ...],
    rsync_targets: tuple[_s3.RsyncTarget, ...],
    local_root: str = "/mnt/nexus-data",
    phase: Literal["all", "filesystem", "postgres"] = "all",
    restored_marker_dir: str | None = None,
) -> str:
    """Render a single bash script that does BOTH:

    1. Writes the rclone config to
       ``~/.config/rclone/rclone.conf`` by writing a same-directory
       ``mktemp`` file and renaming it into place. That carries 0600
       from the first byte (mktemp's construction, preserved by
       rename), leaves no unlink-then-reopen window in which a
       symlink could be planted at the destination, and is atomic
       for a concurrent reader. An ``EXIT`` trap removes the temp
       file, so a mid-script failure cannot strand credentials under
       a fresh name on every run.

       This used to be ``install -m 600 /dev/stdin``, which gave
       the same guarantee more compactly. It was replaced because
       that form asks ``install(1)`` to resolve a *path* to the
       heredoc, and on Ubuntu 26.04 — where coreutils is now uutils
       rather than GNU — that resolution failed with a bare
       ``install: No such file or directory``, aborting the restore
       before it produced any output. ``cat`` reading fd 0 performs
       no path lookup and cannot fail that way.

       An earlier revision wrote directly at the target path under
       ``umask 077``, which was adequate for the stated threat model
       (single-user server) but gave up atomicity and left a brief
       window between ``rm -f`` and the reopen.
    2. Runs the restore body produced by
       :func:`s3_persistence.render_restore_script`.

    Caller ships the combined script via one ``ssh.run_script``
    invocation. This is the cheapest plumbing: a single SSH
    round-trip, no temp-file management on the orchestrator side,
    no risk of a partial write between config and body.
    """
    rclone_config = _s3.render_rclone_config(endpoint)
    restore_body = _s3.render_restore_script(
        endpoint=endpoint,
        postgres_targets=postgres_targets,
        rsync_targets=rsync_targets,
        local_root=local_root,
        phase=phase,
        restored_marker_dir=restored_marker_dir,
    )
    # Strip the shebang + outer ``set -euo pipefail`` from the
    # restore body — the wrapper script provides them. Keeping
    # two shebangs would just be cruft; double ``set -e`` would
    # work but reads weird. We splice the body in after our
    # wrapper preamble.
    body_lines = restore_body.splitlines()
    while body_lines and (
        body_lines[0].startswith("#!")
        or body_lines[0].startswith("# Generated")
        or body_lines[0].strip() == "set -euo pipefail"
        or body_lines[0].strip() == ""
    ):
        body_lines.pop(0)
    body_inner = "\n".join(body_lines)

    return (
        "#!/usr/bin/env bash\n"
        "# Generated by nexus_deploy.s3_restore — do not edit by hand.\n"
        "set -euo pipefail\n"
        "\n"
        "# ---- write rclone config (mode 600, atomically) --------\n"
        "# Write to a fresh same-directory temp file and rename it\n"
        "# into place. Three properties, each of which a simpler form\n"
        "# gives up:\n"
        "#\n"
        "#   mode 0600 from the first byte — mktemp creates with that\n"
        "#   mode by construction, and rename preserves the inode, so\n"
        "#   there is never a moment when the credentials sit in a\n"
        "#   world-readable file.\n"
        "#\n"
        "#   no unlink-then-reopen window — mktemp opens O_EXCL under\n"
        "#   a name that did not exist, so there is nothing for a\n"
        "#   symlink to be planted at, and `mv` replaces a symlink at\n"
        "#   the destination rather than following it.\n"
        "#\n"
        "#   `-T` is load-bearing, not decoration. Without it, a\n"
        "#   destination that happens to be a DIRECTORY makes mv move\n"
        "#   the temp file *into* it — and the EXIT trap then cleans a\n"
        "#   path that no longer holds the file, stranding the\n"
        "#   credentials inside rclone.conf/ instead.\n"
        "#\n"
        "#   atomic for readers — rclone either sees the old config or\n"
        "#   the new one, never a half-written one left behind by an\n"
        "#   SSH session that died mid-write.\n"
        "#\n"
        "# Same shape as the atomic write in nexus_deploy.secret_sync.\n"
        "#\n"
        "# Deliberately NOT `install -m 600 /dev/stdin`, which this\n"
        "# used to be. That form asks install(1) to resolve a *path*\n"
        "# to the heredoc, and on Ubuntu 26.04 — whose coreutils are\n"
        "# now uutils rather than GNU — that resolution failed with a\n"
        "# bare `install: No such file or directory`. `cat` reading\n"
        "# fd 0 involves no path lookup at all and cannot fail that\n"
        "# way. See docs/admin-guides/troubleshooting.md.\n"
        'mkdir -p "$HOME/.config/rclone"\n'
        'RCLONE_CONF_TMP=$(mktemp "$HOME/.config/rclone/.rclone.conf.XXXXXX")\n'
        "# A failure between here and the rename would otherwise leave\n"
        "# a file full of credentials behind under a new name each run.\n"
        "trap 'rm -f \"$RCLONE_CONF_TMP\"' EXIT\n"
        "cat > \"$RCLONE_CONF_TMP\" <<'RCLONE_CONFIG_EOF'\n"
        f"{rclone_config}"
        "RCLONE_CONFIG_EOF\n"
        'mv -fT "$RCLONE_CONF_TMP" "$HOME/.config/rclone/rclone.conf"\n'
        "\n"
        "# ---- restore body -------------------------------------\n"
        f"{body_inner}\n"
    )


# ---------------------------------------------------------------------------
# Orchestration entry point
# ---------------------------------------------------------------------------


def restore_from_s3(
    ssh: SSHClient,
    *,
    env: dict[str, str] | None = None,
    phase: Literal["all", "filesystem", "postgres"] = "all",
    restored_marker_dir: str | None = None,
) -> S3RestoreSkipped | S3RestoreApplied:
    """Pull the latest snapshot from R2 onto the server's local SSD.

    Pipeline-side counterpart to
    :func:`s3_persistence.render_restore_script`. Returns a typed
    outcome:

    * :class:`S3RestoreSkipped` (``"feature_flag_off"``) — the
      feature flag isn't set; pipeline.py proceeds with empty
      data dirs (post-RFC-0001 cutover, there's no legacy
      volume-mount path to fall back to — the only persistence
      mechanism is R2).
    * :class:`S3RestoreSkipped` (``"no_endpoint_env"``) — the flag
      is on but credentials are missing. Treated as "skip with
      warning"; pipeline.py emits a stderr message. This is a
      misconfiguration the operator needs to see, but it's
      survivable (downstream stacks that don't need persistence
      come up fine).
    * :class:`S3RestoreSkipped` (``"fresh_start_empty_s3"``) —
      the restore ran but the bucket has no
      ``snapshots/latest.txt`` yet (brand-new bucket, first-ever
      spinup). docker compose comes up with empty data dirs;
      future teardowns will populate the bucket.
    * :class:`S3RestoreApplied` — restore ran end-to-end.
      ``snapshot_timestamp`` lets pipeline.py log which snapshot
      was applied.

    Any non-zero exit from the rendered bash that *isn't* the
    fresh-start case raises ``subprocess.CalledProcessError`` from
    inside ``ssh.run_script(check=True)``. That propagates up
    pipeline.py as a hard failure — restore corruption should NOT
    let the spinup proceed with half-populated data.

    The ``phase`` parameter splits restore into two halves because
    pg_restore needs the gitea-db / dify-db containers running
    (``docker exec`` target), while the filesystem rsync MUST land
    before compose-up (containers come up reading the seeded
    bind-mounts):

    * ``"filesystem"`` — call BEFORE compose-up; only rsync.
    * ``"postgres"`` — call AFTER compose-up; only pg_restore.
    * ``"all"`` (default) — single-shot; both halves in one
      script. Safe ONLY when the caller guarantees the gitea-db
      / dify-db containers are already running for the duration
      of the restore (otherwise the pg_restore via docker exec
      will fail). The spinup pipeline must NOT use this — its
      containers start at compose-up, between the two halves —
      and uses the split filesystem→postgres calls instead. The
      "all" phase exists for one-off operator scripts and tests
      that restore against an already-running stack.

    ``restored_marker_dir`` restores only the databases not restored
    on this disk before (see
    :func:`s3_persistence.render_restore_script`); the pipeline
    passes :data:`RESTORED_DATABASES_DIR` (#931).
    """
    if not is_enabled(env):
        return S3RestoreSkipped(reason="feature_flag_off")

    endpoint = build_endpoint_from_env(env)
    if endpoint is None:
        # Identify the specific missing/empty names so the operator
        # doesn't have to grep their secret store for the entire list.
        # Reading os.environ here (not the parameter ``env``) is
        # intentional — the production caller passes ``env=None`` and
        # this diagnostic should match what build_endpoint_from_env
        # actually saw. Tests pass an explicit ``env`` dict, which
        # we re-use here.
        source = env if env is not None else os.environ
        missing = [name for name in _REQUIRED_ENV_VAR_NAMES if not source.get(name)]
        sys.stderr.write(
            f"⚠ s3-restore: feature flag {FEATURE_FLAG_ENV}=true but the following "
            f"required env vars are unset or empty: {', '.join(missing)}. "
            "Skipping S3 restore.\n",
        )
        return S3RestoreSkipped(reason="no_endpoint_env")

    postgres_targets, rsync_targets = standard_targets()
    script = render_combined_restore_script(
        endpoint=endpoint,
        postgres_targets=postgres_targets,
        rsync_targets=rsync_targets,
        phase=phase,
        restored_marker_dir=restored_marker_dir,
    )

    # The rendered restore script either:
    #  - exits 0 after "fresh-start: no snapshot in S3" (latest.txt
    #    missing → first-time spinup). Output contains the
    #    "fresh-start" marker.
    #  - exits 0 after a real restore.
    #  - exits non-zero on any other failure (rclone error,
    #    pg_restore failure, malformed latest.txt). check=True
    #    raises CalledProcessError, which is the right behavior:
    #    a partial restore must not silently let the stack come up.
    #
    # Detached: the rclone pull runs for minutes, and the session dropped
    # 75 seconds into one of them while the server carried on (#972). A
    # restore cut off there leaves the pipeline aborted over a half-restored
    # host.
    completed = ssh.run_script(script, check=True, detached=True)
    output = completed.stdout
    # Forward server-side log lines to local stderr so operators see
    # what the remote did. Mirrors mount_persistent_volume's pattern.
    for line in output.splitlines():
        sys.stderr.write(line + "\n")

    if "fresh-start: no snapshot in S3" in output:
        return S3RestoreSkipped(reason="fresh_start_empty_s3")
    if "restore: every postgres database already restored" in output:
        return S3RestoreSkipped(reason="all_databases_restored")

    # Parse the applied timestamp from "→ restore: using snapshot
    # snapshots/<timestamp>" line. If we can't find it (server-side
    # script changed shape), still return Applied — the restore did
    # complete successfully (rc=0), just with a less-informative
    # log line. Falling back to "(unknown timestamp)" keeps the
    # outcome class invariant ("rc=0 means data is in place") even
    # when the diagnostic parsing drifts.
    timestamp = "(unknown)"
    for line in output.splitlines():
        if "→ restore: using snapshot snapshots/" in line:
            # Format: "→ restore: using snapshot snapshots/<TS>"
            with contextlib.suppress(IndexError):
                timestamp = line.split("snapshots/", 1)[1].strip()
            break
    return S3RestoreApplied(snapshot_timestamp=timestamp)


# ---------------------------------------------------------------------------
# Live-host guard (#926)
# ---------------------------------------------------------------------------

# Written once both restore phases of a spin-up have finished, so it
# means "this disk already holds restored state, and anything written
# since is newer than R2". A spin-up that finds it skips the restore:
# `rclone sync` would roll every filesystem target back to the last
# teardown and delete what was added since, and the Postgres phase
# drops and recreates each database before loading its dump.
#
# The marker lives on the server's root disk, which a rebuild teardown
# destroys with the server, so a fresh host can never carry one: the
# restore cannot be skipped by mistake on the path that needs it. A
# disk restored from a Hetzner snapshot does carry it, which is right
# too, since that disk is newer than R2. It sits beside the rsync
# targets, not inside one, so no snapshot ever uploads it.
RESTORE_MARKER = "/mnt/nexus-data/.nexus-restored"

# The host marker covers the filesystem phase, which restores every
# directory whether or not its stack is enabled. The Postgres phase
# can only restore a database whose container runs, so it is tracked
# per database (#931): a file named after the container, written once
# that database was restored or had no dump. A stack enabled later on
# a running server has none, and the next spin-up restores it then.
RESTORED_DATABASES_DIR = "/mnt/nexus-data/.nexus-restored.d"

_MARKER_PRESENT = "restore-marker: present"
_MARKER_ABSENT = "restore-marker: absent"

# Set by spin-up.yml's `storage_area` input, for the release gate only.
STORAGE_AREA_ENV = "NEXUS_STORAGE_AREA"
_AREA_CLAIMED = "storage-area: claimed"


def host_already_restored(ssh: SSHClient) -> bool:
    """Return True iff this server's disk carries :data:`RESTORE_MARKER`.

    Raises :class:`s3_persistence.S3PersistenceError` when the answer
    is neither, rather than reading a failed SSH call as "absent":
    that would restore over a live host, the exact failure this guard
    exists to prevent. A failing ``ssh`` itself raises
    ``CalledProcessError`` via ``check=True``.
    """
    marker = shlex.quote(RESTORE_MARKER)
    completed = ssh.run_script(
        f'if [ -e {marker} ]; then echo "{_MARKER_PRESENT}"; else echo "{_MARKER_ABSENT}"; fi\n',
        check=True,
    )
    lines = completed.stdout.splitlines()
    if _MARKER_PRESENT in lines:
        return True
    if _MARKER_ABSENT in lines:
        return False
    raise _s3.S3PersistenceError(
        f"could not tell whether {RESTORE_MARKER} exists on the server; "
        f"refusing to restore without knowing. Output: {completed.stdout[:200]!r}",
    )


def claim_storage_area(ssh: SSHClient, area: str) -> None:
    """Make sure this server's data belongs to ``area`` of the bucket.

    ``""`` is the top of the bucket, the stack's own backup. A fresh
    server is given to ``area``; one that already belongs elsewhere is
    refused. Either way round, going on would mix the two: work done on a
    server the release gate left behind would be backed up as test data,
    and test data would be backed up as the stack's own.
    """
    if area and not re.fullmatch(_s3.STORAGE_AREA, area):
        raise _s3.S3PersistenceError(
            f"{STORAGE_AREA_ENV} must be lowercase letters, digits and dashes: {area!r}",
        )
    area_file = shlex.quote(_s3.STORAGE_AREA_FILE)
    claim = (
        f"[ ! -e {shlex.quote(RESTORE_MARKER)} ] || exit 0\n"
        f"mkdir -p {shlex.quote(str(PurePosixPath(_s3.STORAGE_AREA_FILE).parent))}\n"
        f"echo {shlex.quote(area)} > {area_file}.new\n"
        f"mv -f {area_file}.new {area_file}\n"
    )
    completed = ssh.run_script(
        "set -euo pipefail\n"
        f"if [ -e {area_file} ]; then\n"
        f'  [ "$(cat {area_file})" != {shlex.quote(area)} ] || echo "{_AREA_CLAIMED}"\n'
        "  exit 0\n"
        "fi\n"
        f"{claim if area else ''}"
        f'echo "{_AREA_CLAIMED}"\n',
        check=True,
    )
    if _AREA_CLAIMED not in completed.stdout.splitlines():
        wanted = f"the storage area {area!r}" if area else "the stack's own backup"
        raise _s3.S3PersistenceError(
            f"the data on this server does not belong to {wanted}; tear the server down first",
        )


def mark_host_restored(ssh: SSHClient) -> None:
    """Write :data:`RESTORE_MARKER`. Call only after both restore phases
    returned: a spin-up that dies between them must restore again on
    its next run, and no one can have written anything worth keeping
    in that window.

    Creates :data:`RESTORED_DATABASES_DIR` first, so a host marker
    never exists without it; :func:`adopt_untracked_databases` reads
    that combination as a server marked before #931."""
    marker = shlex.quote(RESTORE_MARKER)
    ssh.run_script(
        # -e: a failed mkdir must not be followed by the marker.
        f"set -euo pipefail\nmkdir -p {shlex.quote(RESTORED_DATABASES_DIR)}\ntouch {marker}\n",
        check=True,
    )


def mark_all_databases_restored(ssh: SSHClient) -> None:
    """Give every database its file in :data:`RESTORED_DATABASES_DIR`.

    For a Postgres phase that restored nothing on purpose: persistence
    switched off, or an empty bucket. Left untracked, every database
    would be restored by the first spin-up after persistence is
    switched on, or after a snapshot appears, over the data written
    here since. Existing files are kept."""
    postgres_targets, _ = standard_targets()
    marker_dir = PurePosixPath(RESTORED_DATABASES_DIR)
    touches = "".join(
        f"touch {shlex.quote(str(marker_dir / pg.container))}\n" for pg in postgres_targets
    )
    ssh.run_script(
        f"set -euo pipefail\nmkdir -p {shlex.quote(str(marker_dir))}\n{touches}",
        check=True,
    )


def adopt_untracked_databases(ssh: SSHClient) -> None:
    """On a server marked before #931, mark every database as restored.

    Such a server has the host marker but no
    :data:`RESTORED_DATABASES_DIR`, so nothing says which databases
    hold restored or newer data. A database enabled after its
    spin-up may have been used since, and one disabled with
    ``compose down`` keeps its data on disk, so restoring any of them
    could overwrite work. They are all marked instead, which keeps
    the behaviour such a server had; the rebuild teardown after it
    starts the tracking from scratch. Does nothing on any other
    server.
    """
    postgres_targets, _ = standard_targets()
    # Filled under a temporary name and renamed into place, so a run
    # cut off half-way cannot leave a directory that marks only some
    # databases, which the next run would then trust.
    staging = PurePosixPath(RESTORED_DATABASES_DIR + ".adopting")
    touches = "".join(
        f"  touch {shlex.quote(str(staging / pg.container))}\n" for pg in postgres_targets
    )
    completed = ssh.run_script(
        "set -euo pipefail\n"
        f"if [ -e {shlex.quote(RESTORE_MARKER)} ] && "
        f"[ ! -d {shlex.quote(RESTORED_DATABASES_DIR)} ]; then\n"
        f"  mkdir -p {shlex.quote(str(staging))}\n"
        f"{touches}"
        # The destination was just found absent, so this is a rename.
        f"  mv {shlex.quote(str(staging))} {shlex.quote(RESTORED_DATABASES_DIR)}\n"
        '  echo "restore-markers: adopted"\n'
        "fi\n",
        check=True,
    )
    if "restore-markers: adopted" in completed.stdout.splitlines():
        sys.stderr.write(
            f"→ s3-restore: this server was marked before databases were tracked one by "
            f"one; marked all of them restored in {RESTORED_DATABASES_DIR}, so none is "
            "overwritten\n",
        )


# ---------------------------------------------------------------------------
# Teardown-side snapshot (PR-4)
# ---------------------------------------------------------------------------


# Compose-file list for the stop-before-snapshot step. Stops every
# stack that has an RsyncTarget in standard_targets() so we get a
# quiesced filesystem view before rsync runs. Postgres-only stacks
# don't need to appear here — pg_dump is safe against live writers
# (MVCC), so the PostgresDumpTarget snapshot path is race-free on its
# own. Any stack with bind-mounted live data, however, must be stopped
# first, or rsync sees a torn write / half-uploaded file.
#
# v1.0 stops Gitea (repos + lfs), Dify (storage + weaviate + plugins),
# Metabase (H2 + Lucene), HedgeDoc (uploads). Other stacks aren't
# stopped — they don't carry rsync-tracked state, and the longer we
# keep them up the shorter the spinup-side downtime window. If a
# future stack gains an RsyncTarget, extend this list AND add to
# standard_targets() — the invariant is enforced by
# test_standard_stop_compose_files_matches_rsync_targets().
#
# Why Metabase needs to be in the stop-list even though it has no
# Postgres sidecar: the OSS image keeps a H2 database under
# /metabase-data + Lucene search indexes. rsync against those files
# while metabase is actively writing is the canonical "corrupted
# index" footgun — H2 page-file torn writes and Lucene segment
# half-writes both produce a snapshot that restores to "DB cannot
# open" on next spin-up. Stopping the container ensures all in-flight
# writes flushed + file handles closed before rclone touches the dir.
# Same logic applies to HedgeDoc's uploads dir (half-uploaded
# attachments) and Gitea's repos (mid-push pack files).
#
# Paths match the on-server layout the orchestrator already uses
# elsewhere (compose_runner.py writes each stack to
# /opt/docker-server/stacks/<name>/docker-compose.yml).
_STANDARD_STOP_COMPOSE_FILES = (
    "/opt/docker-server/stacks/gitea/docker-compose.yml",
    "/opt/docker-server/stacks/dify/docker-compose.yml",
    "/opt/docker-server/stacks/metabase/docker-compose.yml",
    "/opt/docker-server/stacks/hedgedoc/docker-compose.yml",
    "/opt/docker-server/stacks/planka/docker-compose.yml",
    "/opt/docker-server/stacks/forgejo/docker-compose.yml",
    # A served DuckDB file copied while the server writes to it is a torn
    # page file, the same failure as Metabase's H2 above. Under tini the
    # CLI stops in well under a second, closing the file before rclone
    # reads it.
    "/opt/docker-server/stacks/duckdb/docker-compose.yml",
    # SQLite (Langflow, Label Studio) and Memgraph's WAL copied while
    # written are torn files; stopped, they are closed.
    "/opt/docker-server/stacks/langflow/docker-compose.yml",
    "/opt/docker-server/stacks/label-studio/docker-compose.yml",
    "/opt/docker-server/stacks/memgraph/docker-compose.yml",
    "/opt/docker-server/stacks/ollama/docker-compose.yml",
    "/opt/docker-server/stacks/flowise/docker-compose.yml",
    "/opt/docker-server/stacks/open-notebook/docker-compose.yml",
    "/opt/docker-server/stacks/nifi/docker-compose.yml",
    "/opt/docker-server/stacks/hop/docker-compose.yml",
    "/opt/docker-server/stacks/starrocks/docker-compose.yml",
    # A notebook saved mid-copy is a torn file; stopping first means
    # the snapshot holds the last saved version of each.
    "/opt/docker-server/stacks/jupyter/docker-compose.yml",
    "/opt/docker-server/stacks/marimo/docker-compose.yml",
    "/opt/docker-server/stacks/code-server/docker-compose.yml",
    # Stopped after its database was dumped, so no execution writes an
    # output file the dump does not know about.
    "/opt/docker-server/stacks/kestra/docker-compose.yml",
)

# The runner stack is deliberately absent from both lists. Its bind
# mount holds a `.runner` credentials file that
# `create-runner-file` regenerates deterministically from the shared
# secret on every start, plus an Actions cache that exists to be
# thrown away. Snapshotting either would cost bandwidth to restore
# state that is either reproducible or worthless.


def _build_snapshot_timestamp() -> str:
    """ISO-8601 timestamp in the strict shape the s3_persistence
    snapshot script accepts (no punctuation, UTC).

    Format: ``YYYYMMDDTHHMMSSZ`` (basic ISO-8601 without
    punctuation). Stable lexicographic ordering of timestamped
    snapshots is what the deletion of old snapshots relies on
    (``s3_persistence._prune_lines``); it ignores any other shape.

    Factored out so tests can monkey-patch a deterministic value
    instead of asserting on ``datetime.utcnow``.
    """
    import datetime as _dt

    return _dt.datetime.now(_dt.UTC).strftime("%Y%m%dT%H%M%SZ")


def render_combined_snapshot_script(
    *,
    endpoint: _s3.S3Endpoint,
    stack_slug: str,
    template_version: str,
    timestamp: str,
    postgres_targets: tuple[_s3.PostgresDumpTarget, ...],
    rsync_targets: tuple[_s3.RsyncTarget, ...],
    stop_compose_files: tuple[str, ...] = _STANDARD_STOP_COMPOSE_FILES,
) -> str:
    """Render a single bash script that does BOTH:

    1. Writes the rclone config to ``~/.config/rclone/rclone.conf``
       via same-dir ``mktemp`` + rename — same atomic-write pattern
       as :func:`render_combined_restore_script`, including why it is
       no longer ``install -m 600 /dev/stdin``.
    2. Runs the snapshot body from
       :func:`s3_persistence.render_snapshot_script`, which
       implements the RFC 0001 atomicity contract (stop →
       pg_dump → rclone sync → per-source verify → only-then
       point ``snapshots/latest.txt``).

    Caller ships the combined script via one ``ssh.run_script``
    invocation. Any non-zero exit raises CalledProcessError,
    which the workflow caller MUST treat as "abort teardown,
    leave server up." That's the verify-before-destroy contract:
    we never let ``tofu destroy`` run if the snapshot didn't
    complete cleanly.
    """
    rclone_config = _s3.render_rclone_config(endpoint)
    snapshot_body = _s3.render_snapshot_script(
        endpoint=endpoint,
        stack_slug=stack_slug,
        template_version=template_version,
        timestamp=timestamp,
        postgres_targets=postgres_targets,
        rsync_targets=rsync_targets,
        stop_compose_files=stop_compose_files,
    )
    body_lines = snapshot_body.splitlines()
    while body_lines and (
        body_lines[0].startswith("#!")
        or body_lines[0].startswith("# Generated")
        or body_lines[0].strip() == "set -euo pipefail"
        or body_lines[0].strip() == ""
    ):
        body_lines.pop(0)
    body_inner = "\n".join(body_lines)

    return (
        "#!/usr/bin/env bash\n"
        "# Generated by nexus_deploy.s3_restore — do not edit by hand.\n"
        "set -euo pipefail\n"
        "\n"
        "# ---- write rclone config (mode 600, atomically) --------\n"
        "# Write to a fresh same-directory temp file and rename it\n"
        "# into place. Three properties, each of which a simpler form\n"
        "# gives up:\n"
        "#\n"
        "#   mode 0600 from the first byte — mktemp creates with that\n"
        "#   mode by construction, and rename preserves the inode, so\n"
        "#   there is never a moment when the credentials sit in a\n"
        "#   world-readable file.\n"
        "#\n"
        "#   no unlink-then-reopen window — mktemp opens O_EXCL under\n"
        "#   a name that did not exist, so there is nothing for a\n"
        "#   symlink to be planted at, and `mv` replaces a symlink at\n"
        "#   the destination rather than following it.\n"
        "#\n"
        "#   `-T` is load-bearing, not decoration. Without it, a\n"
        "#   destination that happens to be a DIRECTORY makes mv move\n"
        "#   the temp file *into* it — and the EXIT trap then cleans a\n"
        "#   path that no longer holds the file, stranding the\n"
        "#   credentials inside rclone.conf/ instead.\n"
        "#\n"
        "#   atomic for readers — rclone either sees the old config or\n"
        "#   the new one, never a half-written one left behind by an\n"
        "#   SSH session that died mid-write.\n"
        "#\n"
        "# Same shape as the atomic write in nexus_deploy.secret_sync.\n"
        "#\n"
        "# Deliberately NOT `install -m 600 /dev/stdin`, which this\n"
        "# used to be. That form asks install(1) to resolve a *path*\n"
        "# to the heredoc, and on Ubuntu 26.04 — whose coreutils are\n"
        "# now uutils rather than GNU — that resolution failed with a\n"
        "# bare `install: No such file or directory`. `cat` reading\n"
        "# fd 0 involves no path lookup at all and cannot fail that\n"
        "# way. See docs/admin-guides/troubleshooting.md.\n"
        'mkdir -p "$HOME/.config/rclone"\n'
        'RCLONE_CONF_TMP=$(mktemp "$HOME/.config/rclone/.rclone.conf.XXXXXX")\n'
        "# A failure between here and the rename would otherwise leave\n"
        "# a file full of credentials behind under a new name each run.\n"
        "trap 'rm -f \"$RCLONE_CONF_TMP\"' EXIT\n"
        "cat > \"$RCLONE_CONF_TMP\" <<'RCLONE_CONFIG_EOF'\n"
        f"{rclone_config}"
        "RCLONE_CONFIG_EOF\n"
        'mv -fT "$RCLONE_CONF_TMP" "$HOME/.config/rclone/rclone.conf"\n'
        "\n"
        "# ---- snapshot body ------------------------------------\n"
        f"{body_inner}\n"
    )


def snapshot_to_s3(
    ssh: SSHClient,
    *,
    stack_slug: str,
    template_version: str,
    env: dict[str, str] | None = None,
    timestamp_factory: Callable[[], str] | None = None,
) -> S3SnapshotSkipped | S3SnapshotApplied:
    """Push the current persistent state to R2 atomically.

    Teardown-side counterpart to :func:`restore_from_s3`. Returns
    a typed outcome:

    * :class:`S3SnapshotSkipped` (``"feature_flag_off"``) — the
      stack hasn't opted in. Caller proceeds with the legacy
      teardown path (no snapshot, volume keeps the data on
      Hetzner across teardowns).
    * :class:`S3SnapshotSkipped` (``"no_endpoint_env"``) — flag on
      but credentials missing. **Caller MUST abort the teardown**
      here — the operator opted in to S3 persistence but the
      env is misconfigured; proceeding with ``tofu destroy``
      would mean the next spinup pulls an empty bucket and the
      volume data is the only copy of student state. CLI handler
      maps this to a non-zero exit code.
    * :class:`S3SnapshotApplied` — snapshot written, verified
      (every per-source ``rclone check`` passed), and
      ``snapshots/latest.txt`` updated. Safe to proceed with
      ``tofu destroy``.

    Any non-zero exit from the rendered bash propagates as
    ``CalledProcessError``. That's the atomicity gate: rclone
    drift, pg_dump failure, or compose-stop failure all map to a
    hard abort. The teardown workflow must let it bubble up
    (``set -e`` in the workflow shell step) so ``tofu destroy``
    never runs against an unverified snapshot state.

    ``stack_slug`` + ``template_version`` are caller-supplied so
    the rendered manifest carries the right identity. Production
    callers read them from tofu outputs / env vars; tests inject
    string fixtures. ``timestamp_factory`` is the DI seam — tests
    pass a lambda returning a deterministic value; production
    uses :func:`_build_snapshot_timestamp`.
    """
    if not is_enabled(env):
        return S3SnapshotSkipped(reason="feature_flag_off")

    endpoint = build_endpoint_from_env(env)
    if endpoint is None:
        source = env if env is not None else os.environ
        missing = [name for name in _REQUIRED_ENV_VAR_NAMES if not source.get(name)]
        sys.stderr.write(
            f"✗ s3-snapshot: feature flag {FEATURE_FLAG_ENV}=true but the following "
            f"required env vars are unset or empty: {', '.join(missing)}. "
            "Refusing to teardown — fix the credentials or unset the flag.\n",
        )
        return S3SnapshotSkipped(reason="no_endpoint_env")

    # The server's first boot recorded the area already. Should that have
    # failed, its state would be backed up over the stack's own backup.
    storage_area = (env if env is not None else os.environ).get(STORAGE_AREA_ENV, "")
    if storage_area:
        claim_storage_area(ssh, storage_area)

    postgres_targets, rsync_targets = standard_targets()
    factory = timestamp_factory if timestamp_factory is not None else _build_snapshot_timestamp
    timestamp = factory()

    script = render_combined_snapshot_script(
        endpoint=endpoint,
        stack_slug=stack_slug,
        template_version=template_version,
        timestamp=timestamp,
        postgres_targets=postgres_targets,
        rsync_targets=rsync_targets,
    )

    # Any non-zero exit raises CalledProcessError — let it
    # propagate up to the CLI handler / workflow so tofu destroy
    # never runs against an unverified snapshot. This is the
    # atomicity contract from RFC 0001 §"Atomicity guarantees".
    #
    # Detached: the rclone upload prints nothing for minutes, and the session
    # twice dropped in such a stretch after the snapshot was complete,
    # failing the teardown and leaving the server billing (#941).
    completed = ssh.run_script(script, check=True, detached=True)
    output = completed.stdout
    for line in output.splitlines():
        sys.stderr.write(line + "\n")
    return S3SnapshotApplied(timestamp=timestamp)
