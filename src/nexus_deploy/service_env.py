"""Per-service ``.env`` file generation.

~30 service-specific renderers turn :class:`NexusConfig` +
:class:`BootstrapEnv` into the per-service ``stacks/<svc>/.env``
files (plus the occasional sidecar config — ``garage.toml``,
``s3.json``, the pg-ducklake bootstrap SQL, etc.). Each renderer is a
pure function with snapshot-tested output, and no renderer shells out
to anything: Filestash's bcrypt admin password is hashed in-process with
the ``bcrypt`` library, which a job image cannot be missing (#898).

Architecture:

* :class:`EnvSpec` ties a service name to an enabled-check and a
  render function. The render function takes :class:`NexusConfig`
  + :class:`BootstrapEnv` and returns :class:`RenderedEnv` with the
  KEY=value dict plus optional sidecar files (SQL, JSON, TOML).
* Specs are listed in :data:`_SPECS` in a stable order so per-stack
  snapshot diffs stay readable.
* :func:`render_all_env_files` iterates specs, calls render, writes
  each ``.env`` (and its sidecar files) atomically via
  ``tempfile.mkstemp`` + ``os.replace`` — same pattern as
  :func:`setup.configure_ssh`.
* :func:`append_forgejo_workspace_block` is a separate post-pass:
  the Forgejo workspace .env block (idempotent ``cat >> .env`` with
  marker-block sed-strip) is appended to jupyter / marimo /
  code-server / meltano / prefect when Forgejo is enabled.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import bcrypt

from nexus_deploy.config import DEFAULT_ADMIN_USERNAME, NexusConfig, service_host
from nexus_deploy.infisical import BootstrapEnv, stack_user_email

# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SidecarFile:
    """A non-.env file produced alongside a service's .env (e.g.
    ``stacks/seaweedfs/s3.json``, ``stacks/garage/garage.toml``,
    ``stacks/pg-ducklake/init/00-ducklake-bootstrap.sql``)."""

    relative_path: str
    content: str
    mode: int = 0o644


@dataclass(frozen=True)
class RenderedEnv:
    """Result of a single service's render function.

    ``env_vars`` becomes ``KEY=value`` lines in the ``.env`` file —
    values are emitted verbatim with no quoting (matching the legacy
    bash heredocs, which also wrote unquoted values). Service-specific
    escaping that the consumer expects (e.g. Filestash's ``$$`` for
    docker-compose-substitution-in-bcrypt) happens inside the
    individual render function before the value reaches this struct.
    ``sidecars`` are extra files written alongside.
    ``mode`` is the ``.env`` permission mode — most services use
    0o644; SFTPGo uses 0o600 because it stores admin credentials
    in cleartext.
    """

    env_vars: dict[str, str] = field(default_factory=dict)
    sidecars: tuple[SidecarFile, ...] = ()
    mode: int = 0o644
    skip_reason: str | None = None  # set by render fns when guards fail


@dataclass(frozen=True)
class EnvSpec:
    """Per-service env-file spec.

    ``enabled_check`` returns True when the service should have its
    ``.env`` rendered. Most services are simple ``"<svc>" in enabled``
    membership; some have additional guards (e.g. wikijs needs
    ``WIKIJS_DB_PASS`` non-empty, dify needs both DB + ADMIN passwords).
    The guard is encoded inside the render function (returning
    ``RenderedEnv(skip_reason=...)``) rather than the enabled_check
    so the result count carries the explicit reason.

    ``render`` is a pure callable: takes config + env, returns
    :class:`RenderedEnv`. No I/O — writing happens in
    :func:`render_all_env_files`.
    """

    service_name: str
    enabled_check: Callable[[list[str]], bool]
    render: Callable[[NexusConfig, BootstrapEnv], RenderedEnv]


@dataclass(frozen=True)
class ServiceRenderResult:
    service: str
    status: Literal["rendered", "skipped-not-enabled", "skipped-guard", "failed"]
    detail: str = ""


@dataclass(frozen=True)
class ServiceEnvResult:
    """Aggregate return from :func:`render_all_env_files`."""

    services: tuple[ServiceRenderResult, ...]

    @property
    def rendered(self) -> int:
        return sum(1 for s in self.services if s.status == "rendered")

    @property
    def skipped(self) -> int:
        return sum(1 for s in self.services if s.status.startswith("skipped"))

    @property
    def failed(self) -> int:
        return sum(1 for s in self.services if s.status == "failed")

    @property
    def is_success(self) -> bool:
        return self.failed == 0


class ServiceEnvError(Exception):
    """Raised for hard-fail conditions that should abort the deploy
    (e.g. SFTPGo with empty password — the legacy bash exits 1 with
    a red banner; the Python equivalent raises so the orchestrator
    surfaces rc=2)."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_enabled(name: str) -> Callable[[list[str]], bool]:
    """Standard membership check used by most services."""
    return lambda enabled: name in enabled


def _empty(value: str | None) -> bool:
    """Treat None and "" identically — matches bash ``[ -z "$VAR" ]``."""
    return value is None or value == ""


def _escape_sql(value: str) -> str:
    """SQL-escape a value for a single-quoted string literal —
    doubles every single quote. Used for pg-ducklake's S3-secret
    bootstrap."""
    return value.replace("'", "''")


def _bcrypt_password(plaintext: str) -> str:
    """bcrypt-hash a password, cost 10, in the ``$2y$`` format.

    This used to shell out to ``htpasswd -nbBC 10``, on the stated
    assumption that "every CI runner that runs this code has
    apache2-utils installed". That stopped being true: a Forgejo
    runner's job image has no ``htpasswd``, so the render died on a
    missing binary the first time a tenant enabled Filestash (#898) —
    the same shape as #897, where the missing binary was rsync.

    ``bcrypt`` is used instead, and costs nothing to depend on: it was
    already installed everywhere as a dependency of ``paramiko``.

    **The version marker is load-bearing, and measured.** The library
    emits ``$2b$``; Apache's crypt_blowfish, which produced the hashes
    this function used to return, emits ``$2y$``. With the digest held
    constant and only the marker changed, ``htpasswd -vb`` accepts
    ``$2y$`` and ``$2a$`` and **rejects** ``$2b$``. So the marker is
    rewritten to ``$2y$`` and consumers see exactly the format they saw
    before. (``2b`` and ``2y`` differ only in handling passwords of 255
    bytes or more; these are generated 24-character values.)

    Returns the hash with ``$`` characters un-escaped; the caller
    (Filestash render) handles the docker-compose-specific ``$$``
    escape, since that is a transport-format concern rather than a hash
    concern.
    """
    # bcrypt takes at most 72 bytes, and the library refuses a longer one
    # rather than truncating. htpasswd truncated silently — measured: a
    # 100-character password produced a hash and exit 0 — so a value over
    # the limit used to authenticate on its first 72 bytes and now does
    # not work at all. Refusing is the better half of that trade, but only
    # if it says so: the raw ValueError names bcrypt and not the field.
    # In practice unreachable, because the value is
    # `random_password.filestash_admin` at 24 characters.
    password = plaintext.encode()
    if len(password) > 72:
        raise ServiceEnvError(
            f"filestash_admin_password is {len(password)} bytes; bcrypt hashes at most 72. "
            "Shorten it — a longer value would silently authenticate on its first 72 bytes."
        )
    hashed = bcrypt.hashpw(password, bcrypt.gensalt(rounds=10, prefix=b"2b"))
    _, _, remainder = hashed.decode().partition("$2b$")
    return f"$2y${remainder}"


# ---------------------------------------------------------------------------
# Per-service render functions
# ---------------------------------------------------------------------------
#
# Each returns a RenderedEnv (or RenderedEnv(skip_reason=...) when a
# guard fails).
#
# Convention: a config field that's None or "" produces an empty
# string in the rendered .env line — same as the bash ``${VAR:-}``
# expansion semantic. Tests pin this via per-stack snapshots.


def _render_infisical(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Infisical compose substitutes ENCRYPTION_KEY / AUTH_SECRET /
    POSTGRES_PASSWORD (no INFISICAL_ prefix)."""
    return RenderedEnv(
        env_vars={
            "ENCRYPTION_KEY": c.infisical_encryption_key or "",
            "AUTH_SECRET": c.infisical_auth_secret or "",
            "POSTGRES_PASSWORD": c.infisical_db_password or "",
        },
    )


_PROMETHEUS_REMOTE_WRITE_PLACEHOLDER = "# {{ REMOTE_WRITE_BLOCK }}"


def _render_prometheus_remote_write_block(e: BootstrapEnv) -> str:
    """Build the Prometheus ``remote_write`` config block for the
    grafana stack's prometheus.yml, or a no-op comment when the
    monitoring env vars are unset.

    Two guards must BOTH hold for an active ``remote_write`` block:
    (1) endpoint set, (2) token set. Either missing → the block becomes
    a single-line ``# remote_write disabled`` comment so Prometheus
    happily starts with today's behaviour. This is the
    backwards-compatibility contract from #607: existing stacks
    without Conductor-injected secrets see zero behaviour change.
    (``tenant_id`` is NOT a guard — it has a domain fallback at
    render time, so an unset tenant_id never disables the block.)

    SECURITY: the Bearer token lives inline in the rendered
    prometheus.yml. The file is mode 0o644 (must be readable by the
    non-root Prometheus container process — see :func:`_render_grafana`);
    secrecy rests on the host-access barrier (SSH behind CF Tunnel +
    email OTP). Tenant-label injection happens at the central vmauth
    proxy server-side; the relabel rule below is informational
    defense-in-depth (a malicious tenant can NOT use it to spoof
    another tenant's bucket).

    CARDINALITY: the ``go_*`` / ``process_*`` / ``promhttp_*`` drop
    relabel is the highest-priority cardinality defuse from
    Nexus-Conductor #23 — those series are useless for cross-stack
    monitoring and inflate the central VM's series count per stack.

    MODE: ``monitoring_mode`` ``summary`` loads the recording rules and
    pushes only their five-minute series; unset or ``full`` pushes every
    series that passes the drop rule. Any other value aborts, because
    falling back to ``full`` would send a receiver sized for the summary
    many times what it expects.
    """
    endpoint = (e.monitoring_endpoint or "").strip()
    token = (e.monitoring_token or "").strip()
    if not endpoint or not token:
        return "# remote_write disabled — set MONITORING_ENDPOINT and MONITORING_TOKEN to enable"
    mode = (e.monitoring_mode or "full").strip()
    if mode not in ("full", "summary"):
        raise ServiceEnvError(f"MONITORING_MODE must be 'full' or 'summary', not {mode!r}")
    # Tenant defaults to the stack's domain when TENANT_ID is unset —
    # matches Conductor's expectation that each stack maps 1:1 to a
    # distinct token + tenant pair (its token IS what authorizes the
    # tenant label assignment at vmauth).
    tenant = (e.tenant_id or e.domain or "").strip()
    # Strip trailing slash on the endpoint so we don't end up with
    # `https://host//api/v1/write` — Prometheus would 404 on that.
    endpoint = endpoint.rstrip("/")
    # YAML quoting: emit url / credentials / replacement as JSON-quoted
    # strings. YAML 1.2 is a JSON superset, so any json.dumps(str)
    # output is a valid YAML scalar and handles every problematic
    # character (\" embedded quotes, \\ backslashes, leading {[!,
    # `: ` mapping separators, trailing `#` comment markers, control
    # chars). Without this, an operator-supplied endpoint or token
    # with a YAML-significant character would silently produce an
    # invalid prometheus.yml — Prometheus would refuse to start with
    # a parse error pointing at our generated file. Tokens from some
    # providers contain `=` padding and `_` / `-` which are safe, but
    # we don't want to hand-audit every possible token format.
    url_yaml = json.dumps(f"{endpoint}/api/v1/write")
    token_yaml = json.dumps(token)
    tenant_yaml = json.dumps(tenant)
    if mode == "summary":
        rules = "rule_files:\n  - /etc/prometheus/summary-rules.yml\n\n"
        # Metadata would go out every minute, for series that are not sent.
        # One shard keeps the series of an evaluation together.
        options = (
            "    metadata_config:\n      send: false\n    queue_config:\n      max_shards: 1\n"
        )
        selection = (
            "      # Only the series of summary-rules.yml.\n"
            "      - source_labels: [__name__]\n"
            "        regex: 'nexus:.*'\n"
            "        action: keep\n"
        )
    else:
        rules = ""
        options = ""
        selection = (
            "      # Cardinality defuse (Conductor #23): drop Prometheus-runtime\n"
            "      # series that have no value for cross-stack monitoring.\n"
            "      - source_labels: [__name__]\n"
            "        regex: '(go_|process_|promhttp_).*'\n"
            "        action: drop\n"
        )
    return (
        f"{rules}"
        "remote_write:\n"
        f"  - url: {url_yaml}\n"
        "    authorization:\n"
        "      type: Bearer\n"
        f"      credentials: {token_yaml}\n"
        f"{options}"
        "    write_relabel_configs:\n"
        f"{selection}"
        "      # Informational tenant label — vmauth enforces the real one\n"
        "      # server-side from the token mapping; this is defense-in-depth.\n"
        "      - target_label: tenant\n"
        f"        replacement: {tenant_yaml}\n"
    )


def _render_grafana(
    c: NexusConfig, e: BootstrapEnv, *, prometheus_template: str | None = None
) -> RenderedEnv:
    """Grafana env vars + generated ``prometheus.yml`` sidecar.

    Prometheus' YAML config doesn't support env-var substitution in
    ``remote_write.url`` / ``authorization.credentials`` (only
    ``external_labels`` + a couple of narrow places, per the
    Prometheus docs), so the URL + Bearer token must be baked into
    the config file at render time. We read ``prometheus.yml.template``
    from the grafana stack dir (the human-editable source) and replace
    the single ``{{ REMOTE_WRITE_BLOCK }}`` placeholder with either a
    real ``remote_write`` config or a one-line disabled comment.

    The template file itself is NOT consumed at runtime by Prometheus —
    only the generated ``prometheus.yml`` (gitignored) is bind-mounted
    into the container. Re-generated on every spin-up with the current
    env vars.

    Mode 0o644 (not 0o600 despite the token-in-cleartext): this file
    is bind-mounted into the prometheus container which runs as a
    non-root UID — a stricter mode would lock Prometheus itself out
    of its own config. Token secrecy still rests on the host-access
    barrier (SSH behind CF Tunnel + email OTP).
    """
    # Template content is normally injected by ``render_all_env_files``
    # via a special-case dispatch (parallel to jupyter's spark_enabled
    # kwarg) so the template lives under the same ``stacks_dir`` the
    # rest of the renderer writes into — works with the repo checkout,
    # with installed wheels (where ``stacks/`` is NOT in the
    # site-packages), and with non-standard stacks_dir paths (custom
    # test fixtures). The ``_load_prometheus_template()`` fallback is
    # kept for direct test callers that invoke ``_render_grafana``
    # without going through the orchestration layer.
    template = (
        prometheus_template if prometheus_template is not None else _load_prometheus_template()
    )
    # Fail-fast on template drift: if the placeholder is missing,
    # str.replace silently no-ops and the renderer would produce a
    # prometheus.yml without ANY remote_write block — even when the
    # operator has set MONITORING_ENDPOINT + MONITORING_TOKEN expecting
    # metrics to flow. Catch this at render time so the deploy aborts
    # with an actionable message instead of silently failing to push.
    if _PROMETHEUS_REMOTE_WRITE_PLACEHOLDER not in template:
        raise ServiceEnvError(
            "stacks/grafana/prometheus.yml.template is missing the "
            f"{_PROMETHEUS_REMOTE_WRITE_PLACEHOLDER!r} placeholder — "
            "remote_write rendering can't proceed. Restore the placeholder "
            "(usually at the very bottom of the template) or revert local "
            "edits to that file. Aborting to avoid a silent monitoring-off "
            "deploy.",
        )
    remote_write_block = _render_prometheus_remote_write_block(e)
    prometheus_yml = template.replace(
        _PROMETHEUS_REMOTE_WRITE_PLACEHOLDER, remote_write_block.rstrip("\n")
    )
    return RenderedEnv(
        env_vars={
            "GRAFANA_ADMIN_USER": c.admin_username or DEFAULT_ADMIN_USERNAME,
            "GRAFANA_ADMIN_PASSWORD": c.grafana_admin_password or "",
        },
        sidecars=(
            # mode 0o644: this file is bind-mounted INTO the prometheus
            # container (see stacks/grafana/docker-compose.yml's
            # `./prometheus.yml:/etc/prometheus/prometheus.yml:ro`), and
            # the prom/prometheus image runs as a non-root UID (65534
            # since 2.x). A 0o600 file owned by the host deploy user
            # would be unreadable inside the container, causing
            # Prometheus to fail to start with "permission denied".
            # The Bearer token in this file is still protected by:
            # (a) host-level access requires SSH which is locked behind
            # the Cloudflare Tunnel + email OTP, (b) the same token is
            # already pushed to Infisical + lives in Actions secrets —
            # the file is not the only place it exists. Matches the
            # mode of other bind-mounted configs in this stack
            # (loki-config.yml, promtail-config.yml).
            SidecarFile(relative_path="prometheus.yml", content=prometheus_yml, mode=0o644),
        ),
    )


def _load_prometheus_template() -> str:
    """Load ``stacks/grafana/prometheus.yml.template`` from the repo.

    Resolved relative to this Python file: the package layout has
    ``src/nexus_deploy/service_env.py`` and ``stacks/grafana/...`` as
    siblings under the project root. Tests can monkey-patch this
    function to inject a fixture template.
    """
    project_root = Path(__file__).resolve().parents[2]
    template_path = project_root / "stacks" / "grafana" / "prometheus.yml.template"
    return template_path.read_text(encoding="utf-8")


def _render_dagster(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    return RenderedEnv(env_vars={"DAGSTER_DB_PASSWORD": c.dagster_db_password or ""})


def _render_kestra(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    return RenderedEnv(
        env_vars={
            "KESTRA_ADMIN_USER": e.kestra_username,
            "KESTRA_ADMIN_PASSWORD": c.kestra_admin_password or "",
            "KESTRA_DB_PASSWORD": c.kestra_db_password or "",
            "KESTRA_URL": f"https://{service_host('kestra', e.domain or '', e.subdomain_separator)}",
        },
    )


def _render_cloudbeaver(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    return RenderedEnv(
        env_vars={
            "CB_SERVER_NAME": "Nexus CloudBeaver",
            "CB_SERVER_URL": f"https://{service_host('cloudbeaver', e.domain or '', e.subdomain_separator)}",
            "CB_ADMIN_NAME": "nexus-cloudbeaver",
            "CB_ADMIN_PASSWORD": c.cloudbeaver_admin_password or "",
        },
    )


def _render_meilisearch(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Meilisearch: MEILI_MASTER_KEY gates ALL API endpoints (read +
    write + admin). CF Access at the edge is the outer perimeter; the
    master key is the inner per-request auth Meilisearch's own
    admin/data endpoints check.

    Fail-fast guard (same pattern as SFTPGo): if the master key is
    empty/missing we raise instead of silently writing an empty
    MEILI_MASTER_KEY into the .env. Without it Meilisearch with
    MEILI_ENV=production refuses to start, so silent-empty would
    produce a container that restart-loops with a cryptic error
    instead of a clear deploy-time failure pointing at the missing
    Tofu/Infisical sync. Most common cause for an empty key on an
    existing deploy: spin-up was run before initial-setup applied
    the new random_password.meilisearch_master_key resource —
    operator needs to `tofu apply` the stack module first."""
    if _empty(c.meilisearch_master_key):
        raise ServiceEnvError(
            "Meilisearch enabled but MEILI_MASTER_KEY is empty — run "
            "`tofu apply` (initial-setup workflow) to generate "
            "random_password.meilisearch_master_key + push to Infisical, "
            "then re-run spin-up. Aborting to avoid a restart-looping "
            "container with no auth.",
        )
    return RenderedEnv(env_vars={"MEILI_MASTER_KEY": c.meilisearch_master_key or ""})


def _render_hedgedoc(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """HedgeDoc: needs CMD_DOMAIN (composed from BootstrapEnv.domain
    + subdomain_separator), the random_password-backed session
    secret, and a dedicated Postgres password. The admin email +
    password used by the services-configure hook to seed the
    admin account are NOT rendered into ``.env`` — the hook reads
    them straight from :class:`NexusConfig` /
    :class:`BootstrapEnv`, and the docker-compose doesn't reference
    them either. We still guard their non-emptyness here so the
    failure mode (locked-out HedgeDoc with no admin) surfaces at
    the same deploy phase as the other missing secrets, with one
    actionable error message for the operator.

    Infisical naming reference (operators grepping the error
    message should find these keys directly):

    - ``/hedgedoc/HEDGEDOC_SESSION_SECRET`` — empty → HedgeDoc
      generates one at runtime and rotates it on every container
      restart, silently logging users out.
    - ``/hedgedoc/HEDGEDOC_DB_PASSWORD`` — empty → dedicated
      Postgres init crashes with a cryptic auth error.
    - ``/hedgedoc/HEDGEDOC_PASSWORD`` — empty → services-configure
      hook seeds an account with empty password, and with
      CMD_ALLOW_EMAIL_REGISTER=false (the post-#618 default)
      that leaves HedgeDoc with no way to log in at all.
    - ``/hedgedoc/HEDGEDOC_USERNAME`` (=BootstrapEnv.admin_email)
      — same failure mode as empty password.
    """
    missing = []
    if _empty(c.hedgedoc_session_secret):
        missing.append("HEDGEDOC_SESSION_SECRET (Infisical /hedgedoc)")
    if _empty(c.hedgedoc_db_password):
        missing.append("HEDGEDOC_DB_PASSWORD (Infisical /hedgedoc)")
    if _empty(c.hedgedoc_admin_password):
        missing.append("HEDGEDOC_PASSWORD (Infisical /hedgedoc)")
    if _empty(e.admin_email):
        missing.append("HEDGEDOC_USERNAME (Infisical /hedgedoc, = BootstrapEnv.admin_email)")
    if missing:
        raise ServiceEnvError(
            f"HedgeDoc enabled but {', '.join(missing)} empty — run "
            "`tofu apply` (initial-setup workflow) to generate "
            "random_password.hedgedoc_session_secret + "
            "random_password.hedgedoc_db_password + "
            "random_password.hedgedoc_admin "
            "+ push to Infisical, then re-run spin-up. Aborting to avoid "
            "an insecure-sessions / DB-auth-failure / lockout container.",
        )
    domain_host = service_host("hedgedoc", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            "HEDGEDOC_SESSION_SECRET": c.hedgedoc_session_secret or "",
            "HEDGEDOC_DB_PASSWORD": c.hedgedoc_db_password or "",
            "HEDGEDOC_DOMAIN": domain_host,
        },
    )


def _render_planka(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Planka: kanban board. Needs the absolute public URL (Planka
    bakes it into absolute links + secure-cookie flags via TRUST_PROXY),
    a dedicated Postgres password, a SECRET_KEY for session/token
    signing, and the DEFAULT_ADMIN_* trio used to seed the single admin
    account on first boot.

    Fail-fast guard (same pattern as HedgeDoc): empty secrets surface
    here, at render time, with one actionable message — rather than as a
    container that comes up with broken sessions, a crashed Postgres
    init, or a lockout with no admin account.

    Infisical naming reference (operators grepping the error message
    should find these keys directly):

    - ``/planka/PLANKA_SECRET_KEY`` — empty → Planka can't sign
      sessions/tokens; logins fail.
    - ``/planka/PLANKA_DB_PASSWORD`` — empty → dedicated Postgres init
      crashes with an auth error.
    - ``/planka/PLANKA_PASSWORD`` — empty → the seeded admin account
      has no usable password.
    - ``/planka/PLANKA_USERNAME`` (=BootstrapEnv.admin_email) — empty →
      DEFAULT_ADMIN_EMAIL unset, so no admin account is seeded at all.
    """
    missing = []
    if _empty(c.planka_secret_key):
        missing.append("PLANKA_SECRET_KEY (Infisical /planka)")
    if _empty(c.planka_db_password):
        missing.append("PLANKA_DB_PASSWORD (Infisical /planka)")
    if _empty(c.planka_admin_password):
        missing.append("PLANKA_PASSWORD (Infisical /planka)")
    if _empty(e.admin_email):
        missing.append("PLANKA_USERNAME (Infisical /planka, = BootstrapEnv.admin_email)")
    if missing:
        raise ServiceEnvError(
            f"Planka enabled but {', '.join(missing)} empty — run "
            "`tofu apply` (initial-setup workflow) to generate "
            "random_password.planka_secret_key + "
            "random_password.planka_db_password + "
            "random_password.planka_admin + push to Infisical, then "
            "re-run spin-up. Aborting to avoid a broken-sessions / "
            "DB-auth-failure / no-admin container.",
        )
    domain_host = service_host("planka", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            "PLANKA_BASE_URL": f"https://{domain_host}",
            "PLANKA_SECRET_KEY": c.planka_secret_key or "",
            "PLANKA_DB_PASSWORD": c.planka_db_password or "",
            "PLANKA_ADMIN_EMAIL": e.admin_email or "",
            "PLANKA_ADMIN_PASSWORD": c.planka_admin_password or "",
            # Admin login username. Falls back to "nexus" (the Tofu
            # admin_username default) rather than "admin" to avoid a
            # predictable default — see issue #626.
            "PLANKA_ADMIN_USERNAME": c.admin_username or "nexus",
        },
    )


def _render_streamlit(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Streamlit: the shared PostgreSQL password, and nothing else.

    Deliberately NOT fail-fast, unlike Cube, which reads the same value.
    Cube cannot answer a single query without it; Streamlit is an app
    server, and an app that never opens a database is perfectly normal
    here. The shipped example checks for the variable itself and says so
    on the page rather than failing a deployment that had no reason to
    fail.

    The Forgejo workspace coordinates are appended to this same ``.env``
    afterwards by :func:`append_forgejo_workspace_block` — which is also
    why this render must run even when it has nothing of its own to
    write: that helper skips a service whose ``.env`` does not exist.
    """
    del e
    return RenderedEnv(
        env_vars={"POSTGRES_PASSWORD": c.postgres_password or ""},
        # The file carries the shared database password.
        mode=0o600,
    )


def _render_shiny(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Shiny Server: the shared PostgreSQL password, and nothing else.

    The R counterpart of :func:`_render_streamlit`, and not fail-fast for
    the same reason: this is an app server, and an app that never opens a
    database is normal. The shipped example checks the variable itself
    and says so on the page.

    The Forgejo workspace coordinates are appended to this same ``.env``
    afterwards by :func:`append_forgejo_workspace_block`, which skips a
    service whose ``.env`` does not exist — so this render must run even
    though it has only one value of its own.
    """
    del e
    return RenderedEnv(
        env_vars={"POSTGRES_PASSWORD": c.postgres_password or ""},
        # The file carries the shared database password.
        mode=0o600,
    )


def _render_cassandra(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Cassandra: the superuser password the admin hook needs.

    Fail-fast, unlike the two app-server renderers above. The hook uses
    this value to create ``nexus-cassandra`` and then drops the built-in
    ``cassandra`` superuser. With an empty value the hook would create a
    role nobody can log in as and then delete the only account that could
    — locking the database out of its own deployment.

    ``NEXUS_CASSANDRA_PASSWORD`` reaches the container through its
    ``.env``, and the hook reads it from the container's own environment
    rather than embedding it in a ``docker exec`` argument list.

    The value is interpolated into a single-quoted CQL string literal, so
    the character-class check is enforced here rather than assumed — the
    same guard :func:`_render_neo4j` carries.

    Infisical naming reference: ``/cassandra/CASSANDRA_PASSWORD``.
    """
    del e
    password = c.cassandra_admin_password or ""
    if _empty(password):
        raise ServiceEnvError(
            "Cassandra enabled but CASSANDRA_ADMIN_PASS (Infisical /cassandra) "
            "empty — run `tofu apply` (initial-setup workflow) to generate "
            "random_password.cassandra_admin, then re-run spin-up. Aborting to "
            "avoid dropping the built-in superuser with no replacement able to "
            "log in.",
        )
    if not re.fullmatch(r"[A-Za-z0-9]+", password):
        raise ServiceEnvError(
            "Cassandra password contains characters outside [A-Za-z0-9]. The "
            "admin hook embeds it in a single-quoted CQL string literal, which "
            "only holds while random_password.cassandra_admin keeps "
            "`special = false`.",
        )
    return RenderedEnv(
        env_vars={"NEXUS_CASSANDRA_PASSWORD": password},
        # The file carries the only account that can log in.
        mode=0o600,
    )


def _render_hive_metastore(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Hive Metastore: its own Postgres, plus the R2 credentials it needs
    to resolve an ``s3a://`` table location.

    The R2 half is not optional decoration. The metastore resolves the
    FileSystem for a table's ``LOCATION`` when the table is created —
    EXTERNAL or not — so registering a table on object storage without
    credentials fails with ``NoAuthWithAWSException``, and without the
    hadoop-aws classpath entry the compose file sets, with
    ``ClassNotFoundException: org.apache.hadoop.fs.s3a.S3AFileSystem``.
    Both were measured against a real object store.

    Fail-fast on the database password only. The R2 values are emitted
    empty when absent: a metastore with a local warehouse and no object
    storage is a perfectly reasonable thing to run, and it is the same
    ``r2_data_*`` group MLflow and Unity Catalog read.

    Infisical naming reference: ``/hive-metastore/HIVE_DB_PASSWORD``.
    """
    del e
    if _empty(c.hive_db_password):
        raise ServiceEnvError(
            "Hive Metastore enabled but HIVE_DB_PASS (Infisical /hive-metastore) "
            "empty — run `tofu apply` (initial-setup workflow) to generate "
            "random_password.hive_db_password, then re-run spin-up. Aborting to "
            "avoid a Postgres container that restart-loops with no auth.",
        )
    return RenderedEnv(
        env_vars={
            "HIVE_DB_PASSWORD": c.hive_db_password or "",
            "R2_ENDPOINT": c.r2_data_endpoint or "",
            "R2_ACCESS_KEY": c.r2_data_access_key or "",
            "R2_SECRET_KEY": c.r2_data_secret_key or "",
        },
        # The file carries the database password and the R2 keys.
        mode=0o600,
    )


def _render_mindsdb(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """MindsDB: the application account and its own Postgres.

    Fail-fast on both, and the first one is a security boundary rather
    than a convenience. Measured on ``mindsdb/mindsdb:v26.1.0`` with no
    ``MINDSDB_PASSWORD``: ``POST /api/sql/query`` answers unauthenticated
    requests, and the MySQL wire protocol accepts user ``mindsdb`` with an
    **empty** password from anywhere on ``app-network``. With it, the same
    SQL endpoint answers 401 and the wire refuses ``mindsdb``. An empty
    value here would therefore publish an unauthenticated SQL engine that
    can open connections to every other database in the deployment.

    The container's own config file prints ``"user": "mindsdb",
    "password": ""`` either way, so it is not what governs and is not
    worth reading.

    Infisical naming reference: ``/mindsdb/MINDSDB_PASSWORD``.
    """
    del e
    missing = []
    if _empty(c.mindsdb_password):
        missing.append("MINDSDB_PASS (Infisical /mindsdb)")
    if _empty(c.mindsdb_db_password):
        missing.append("MINDSDB_DB_PASS (Infisical /mindsdb)")
    if missing:
        raise ServiceEnvError(
            f"MindsDB enabled but {', '.join(missing)} empty — run `tofu apply` "
            "(initial-setup workflow) to generate random_password.mindsdb_password "
            "and random_password.mindsdb_db_password, then re-run spin-up. "
            "Aborting rather than starting an SQL engine that answers "
            "unauthenticated requests.",
        )
    return RenderedEnv(
        env_vars={
            "MINDSDB_PASSWORD": c.mindsdb_password or "",
            "MINDSDB_DB_PASSWORD": c.mindsdb_db_password or "",
        },
        # The file carries both accounts.
        mode=0o600,
    )


def _render_hue(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Hue: a generated Django secret key, its own Postgres, and the
    credentials for the engines its editor is pointed at.

    ``HUE_SECRET_KEY`` is the one that matters most. The image ships a
    hardcoded key in ``z-hue-overrides.ini`` — the literal string
    ``kasdlfjknasdfl3hbaksk3bwkasdfkasdfba23asdf``, readable by anyone
    who pulls the image — and Django signs session cookies with it. An
    empty value here would leave that key in place, so this fails fast
    rather than starting a Hue whose sessions anyone can forge.

    ``HUE_DOMAIN`` is the hostname the browser uses, and it is what Hue
    turns into Django's ``CSRF_TRUSTED_ORIGINS``. Without it every POST,
    the login included, is refused with "Origin checking failed" — which
    the user sees as a bare "CSRF error" page. Composed with
    ``service_host`` so a multi-tenant fork with ``subdomain_separator``
    set gets the flat hostname, as Apicurio and MLflow do.

    ``POSTGRES_PASSWORD`` and ``CLICKHOUSE_PASSWORD`` are the engines
    behind two of the three configured interpreters. They are emitted
    empty when absent rather than raising: an interpreter whose stack is
    disabled shows a connection error in the editor, which is the right
    outcome, not a reason to abort a deployment.

    Infisical naming reference: ``/hue/HUE_PASSWORD``.
    """
    missing = []
    if _empty(e.domain):
        missing.append("DOMAIN (bootstrap env)")
    if _empty(c.hue_secret_key):
        missing.append("HUE_SECRET_KEY (Infisical /hue)")
    if _empty(c.hue_db_password):
        missing.append("HUE_DB_PASS (Infisical /hue)")
    # Not emitted below — the admin hook carries it — but checked here
    # because an empty value makes that hook report `skipped-not-ready`
    # and say nothing else, and Hue then hands the superuser account to
    # whoever opens the URL first. A silent regression of exactly the
    # thing the hook exists to prevent.
    if _empty(c.hue_admin_password):
        missing.append("HUE_ADMIN_PASS (Infisical /hue)")
    if missing:
        raise ServiceEnvError(
            f"Hue enabled but {', '.join(missing)} empty — run `tofu apply` "
            "(initial-setup workflow) to generate the three random_password "
            "resources this stack needs, then re-run spin-up. Aborting rather "
            "than running Django with the key published in the image.",
        )
    return RenderedEnv(
        env_vars={
            "HUE_SECRET_KEY": c.hue_secret_key or "",
            "HUE_DB_PASSWORD": c.hue_db_password or "",
            "HUE_DOMAIN": service_host("hue", e.domain or "", e.subdomain_separator),
            "POSTGRES_PASSWORD": c.postgres_password or "",
            "CLICKHOUSE_PASSWORD": c.clickhouse_admin_password or "",
        },
        # The file carries the session-signing key and three passwords.
        mode=0o600,
    )


def _render_apicurio(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Apicurio Registry: its own Postgres, plus the hostname its UI needs.

    ``APICURIO_DOMAIN`` is load-bearing rather than cosmetic. The UI is a
    single-page app: it reads ``REGISTRY_API_URL`` at container start,
    writes it into ``config.js``, and the **browser** then calls that URL.
    An empty value there produces a UI that loads and can reach nothing,
    which looks like a broken registry rather than a missing variable.

    Composed with ``service_host`` so a multi-tenant fork with
    ``subdomain_separator='-'`` gets the flat hostname, as Lakekeeper and
    MLflow do.
    """
    missing = []
    if _empty(c.apicurio_db_password):
        missing.append("APICURIO_DB_PASS (Infisical /apicurio)")
    if _empty(e.domain):
        missing.append("DOMAIN (bootstrap env)")
    if missing:
        raise ServiceEnvError(
            f"Apicurio enabled but {', '.join(missing)} empty — run `tofu apply` "
            "(initial-setup workflow) to generate "
            "random_password.apicurio_db_password, then re-run spin-up. Aborting "
            "to avoid a registry whose UI cannot reach its own API.",
        )
    return RenderedEnv(
        env_vars={
            "APICURIO_DB_PASSWORD": c.apicurio_db_password or "",
            "APICURIO_DOMAIN": service_host("apicurio", e.domain or "", e.subdomain_separator),
        },
        # The file carries a database password.
        mode=0o600,
    )


def _render_cube(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Cube: semantic layer over the shared `postgres` stack.

    Two values, and the compose file cannot start without either:

    - ``POSTGRES_PASSWORD`` — the connection to the shared `postgres`
      stack, read as ``CUBEJS_DB_PASS``. Same source as PostgREST's:
      ``NexusConfig``, not ``BootstrapEnv``, and no Infisical folder of
      its own because it is the same value the `postgres` stack uses.
    - ``CUBE_API_SECRET`` — signs and verifies the JWTs of Cube's REST,
      GraphQL and SQL APIs. It is not a login; Cube has no user
      management and Cloudflare Access is the gate. It matters because a
      BI tool connecting from outside presents a token signed with it,
      and an empty value leaves Cube accepting whatever its runtime
      default produces.

    Fail-fast rather than a container that comes up and then answers
    every query with a connection error — the phase that would report
    that is compose-up, three steps away from the cause.

    Infisical naming reference: ``/cube/CUBE_API_SECRET``.
    """
    missing = []
    if _empty(c.postgres_password):
        missing.append("POSTGRES_PASSWORD (shared postgres stack secret)")
    if _empty(c.cube_api_secret):
        missing.append("CUBE_API_SECRET (Infisical /cube)")
    if missing:
        raise ServiceEnvError(
            f"Cube enabled but {', '.join(missing)} empty — run `tofu apply` "
            "(initial-setup workflow) to generate random_password.cube_api_secret "
            "and the shared postgres password, then re-run spin-up. Aborting to "
            "avoid a semantic layer that cannot reach the warehouse it exists to "
            "describe.",
        )
    return RenderedEnv(
        env_vars={
            "POSTGRES_PASSWORD": c.postgres_password or "",
            "CUBE_API_SECRET": c.cube_api_secret or "",
        },
        # 0600, like the fifteen other renderers whose file carries a
        # credential. Both values here are one: the warehouse password, and
        # the secret that signs every token Cube accepts — anyone who can
        # read it can mint one.
        mode=0o600,
    )


def _render_datacontract_editor(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Data Contract Editor: point its test runner at our own API.

    The editor ships a *default* test server — ``api.datacontract.com``,
    a hosted third party — and upstream hardcodes ``tests.enabled`` to
    true. So the Tests tab works out of the box and sends the contract
    off the server, with nobody having switched anything on. Observed on
    a live deployment: "Run tests via: https://api.datacontract.com".

    Same shape as the AI assistant this stack disables, and the same
    answer: keep the data here. ``TESTS_SERVER_URL`` overrides the
    default, so the button points at the datacontract-api stack instead.

    It will probably fail there, and that is the better failure. The
    request leaves the visitor's browser, so it is cross-origin to a
    hostname behind Cloudflare Access, whose per-service applications
    carry no CORS configuration in this repository — and the API demands
    an ``x-api-key`` the editor has no way to send. A test button that
    errors is worth more than one that quietly publishes a contract, and
    this is the direction to fail in while that gap is open.

    Not a credential, so the default 0644 stands: the value is a public
    hostname this repository prints in a dozen other places.
    """
    return RenderedEnv(
        env_vars={
            "TESTS_SERVER_URL": (
                f"https://{service_host('datacontract-api', e.domain or '', e.subdomain_separator)}"
            ),
        },
    )


def _render_datacontract_api(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Data Contract CLI API: one value, and it is the only thing between
    the endpoints and every other container on ``app-network``.

    The stack sets ``DATACONTRACT_CLI_API_ALLOW_PRIVATE_NETWORK=true`` so a
    contract can be tested against postgres, trino, lakekeeper and garage —
    the whole reason to run the tool next to the data. That makes the
    service an SSRF-shaped capability by design, and the API key is what
    keeps it from being an open one: with it, every API operation needs an
    ``x-api-key`` header (401 without, 403 with the wrong one).

    So this fails fast rather than starting a container that would answer
    `POST /test` to anything that can reach port 4242. Cloudflare Access
    covers the public hostname; it does not cover the Docker network.

    Infisical naming reference: ``/datacontract/DATACONTRACT_API_KEY``.
    """
    if _empty(c.datacontract_api_key):
        raise ServiceEnvError(
            "datacontract-api enabled but DATACONTRACT_API_KEY (Infisical "
            "/datacontract) is empty — run `tofu apply` (initial-setup "
            "workflow) to generate random_password.datacontract_api_key, then "
            "re-run spin-up. Aborting rather than starting an API that is "
            "allowed to reach private addresses and asks nothing of its "
            "callers.",
        )
    return RenderedEnv(
        env_vars={"DATACONTRACT_API_KEY": c.datacontract_api_key or ""},
        # 0600: the value is the only credential guarding an endpoint that
        # can read the stack's databases.
        mode=0o600,
    )


def _render_duckdb(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """DuckDB server: the Quack token, which is the server's whole access
    control.

    The compose command passes it to ``quack_serve`` with ``getenv()``.
    Empty, ``quack_serve`` rejects it (the minimum is four characters) and
    ``-bail`` stops the container, so nothing would be served unguarded —
    but that failure only shows up as a restart loop after the deploy has
    reported success. Failing here names the cause instead.

    Infisical naming reference: ``/duckdb/DUCKDB_QUACK_TOKEN``.
    """
    del e
    if _empty(c.duckdb_quack_token):
        raise ServiceEnvError(
            "duckdb enabled but DUCKDB_QUACK_TOKEN (Infisical /duckdb) is "
            "empty — run `tofu apply` (initial-setup workflow) to generate "
            "random_password.duckdb_quack_token, then re-run spin-up. "
            "Aborting rather than starting a server that cannot accept a "
            "single client.",
        )
    return RenderedEnv(
        env_vars={"DUCKDB_QUACK_TOKEN": c.duckdb_quack_token or ""},
        # 0600: whoever reads the token can run any SQL on the server.
        mode=0o600,
    )


def _render_postgrest(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """PostgREST: auto-generated REST API over the shared `postgres` stack.

    PostgREST needs:
    - ``POSTGRES_PASSWORD`` for the connection string to the shared
      `postgres` stack (read via ``${POSTGRES_PASSWORD}`` in the compose
      file's ``PGRST_DB_URI``).
    - ``POSTGREST_JWT_SECRET`` to verify bearer tokens that elevate past
      the anonymous role. Without a stable secret PostgREST would either
      reject all JWTs or accept anything depending on the runtime
      default — both are deploy-broken-but-silent states.
    - ``DOMAIN`` for the OpenAPI server URL embedded in the generated
      spec, so Swagger-UI-style consumers hit the right host.

    Fail-fast guard: if either secret is empty, surface here at render
    time with one actionable message rather than a container that comes
    up unable to talk to its DB or with broken auth semantics.

    Infisical naming reference:

    - ``/postgrest/POSTGREST_JWT_SECRET`` — empty → JWT verification
      unusable.
    - shared ``POSTGRES_PASSWORD`` from ``NexusConfig`` (not
      ``BootstrapEnv`` — that dataclass carries only non-secret
      bootstrap metadata). Read as ``c.postgres_password``; it has no
      Infisical folder of its own because it's the same value the
      `postgres` stack itself uses.
    """
    missing = []
    if _empty(c.postgrest_jwt_secret):
        missing.append("POSTGREST_JWT_SECRET (Infisical /postgrest)")
    if _empty(c.postgres_password):
        missing.append("POSTGRES_PASSWORD (shared postgres stack secret)")
    if missing:
        raise ServiceEnvError(
            f"PostgREST enabled but {', '.join(missing)} empty — run "
            "`tofu apply` (initial-setup workflow) to generate "
            "random_password.postgrest_jwt_secret + the shared "
            "postgres password, then re-run spin-up. Aborting to "
            "avoid a container that can't reach its DB or has "
            "broken JWT verification.",
        )
    return RenderedEnv(
        env_vars={
            "POSTGRES_PASSWORD": c.postgres_password or "",
            "POSTGREST_JWT_SECRET": c.postgrest_jwt_secret or "",
        },
    )


def _render_lakekeeper(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Lakekeeper: Iceberg REST Catalog. Needs a dedicated Postgres DSN, and
    a hostname for the browser UI.

    LAKEKEEPER_DOMAIN reaches the compose file as
    ``LAKEKEEPER__UI__LAKEKEEPER_URL`` and **only** that. It used to feed
    ``LAKEKEEPER__BASE_URI`` as well, which was wrong in a way that took a
    while to see: Lakekeeper returns BASE_URI to Iceberg clients as
    ``overrides.uri`` in its ``/v1/config`` response, and PyIceberg follows
    that override for every later call. A public hostname there routes API
    clients into Cloudflare Access, which answers with an HTML login page --
    so ``load_catalog()`` works and the next call fails on unparseable JSON.
    BASE_URI is now hardcoded to the in-cluster address in the compose file.

    Fail-fast guard (same pattern as Meilisearch / HedgeDoc): empty
    DB password crashes the Postgres init on first start with a
    cryptic auth-failed log. Abort at deploy time with a clear
    error pointing at the missing Tofu apply / Infisical sync.

    LAKEKEEPER_DOMAIN is composed from BootstrapEnv.domain via
    service_host so multi-tenant forks with subdomain_separator='-'
    get the flat-subdomain hostname (lakekeeper-user1.example.com)
    instead of lakekeeper.user1.example.com.

    LAKEKEEPER__PG_ENCRYPTION_KEY reuses the DB password rather than adding a
    field. Lakekeeper encrypts stored warehouse credentials with it, and warns
    loudly at startup when it is left unset: "THIS IS UNSAFE! Using default
    encryption key for secrets in postgres". Both values are generated by the
    same `random_password` and live in the same Postgres, so a separate secret
    would widen the blast radius of a leak by exactly nothing while adding a
    field that can drift. It must stay stable across spin-ups or previously
    stored credentials become undecryptable -- which it does, because Tofu
    keeps the password in state.

    The R2 block is deliberately NOT passed to the container. Lakekeeper does
    not read storage config from the environment; a warehouse carries its own
    storage profile, created over the management API by
    ``render_lakekeeper_hook``. The bucket and keys therefore reach the hook
    from NexusConfig directly and never enter this stack's .env, which keeps
    the R2 secret out of a file on the server.
    """
    if _empty(c.lakekeeper_db_password):
        raise ServiceEnvError(
            "Lakekeeper enabled but LAKEKEEPER_DB_PASSWORD is empty — "
            "`tofu apply` in tofu/stack generates "
            "random_password.lakekeeper_db_password and the same run pushes "
            "it to Infisical; an empty value here means one of those did not "
            "complete, so check both steps in this run's log. Aborting to "
            "avoid a restart-looping Postgres container with no auth.",
        )
    domain_host = service_host("lakekeeper", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            "LAKEKEEPER_DB_PASSWORD": c.lakekeeper_db_password or "",
            "LAKEKEEPER_DOMAIN": domain_host,
            "LAKEKEEPER_PG_ENCRYPTION_KEY": c.lakekeeper_db_password or "",
        },
    )


def _render_mlflow(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """MLflow: dedicated Postgres, R2 as the artifact store, plus a hostname.

    ``MLFLOW_DOMAIN`` is load-bearing rather than cosmetic. MLflow 3.x
    validates the Host header and answers anything unexpected with ``403
    Invalid Host header - possible DNS rebinding attack detected``, so the
    compose file passes this into ``--allowed-hosts`` alongside the in-cluster
    name. An empty value there silently locks the browser out of a server that
    is otherwise healthy.

    Composed via ``service_host`` so multi-tenant forks with
    ``subdomain_separator='-'`` get the flat hostname, exactly as Lakekeeper
    does.

    **The R2 block IS passed here, unlike Lakekeeper's.** That stack keeps its
    credentials out of the .env because a warehouse carries its own storage
    profile, set over the management API by a hook. MLflow has no such API --
    it reads the artifact store at startup -- so this follows the Unity
    Catalog pattern instead and the values reach the container through the
    env file.

    Two fail-fast guards, both for the same reason: the failure they prevent
    surfaces far from its cause.

    An empty DB password crashes the Postgres init on first start with a
    cryptic auth-failed log — same reasoning as Lakekeeper and Meilisearch.

    An incomplete R2 block is the subtler one. Rendering it empty leaves
    ``--artifacts-destination s3:///mlflow``, which the server accepts at
    startup: it answers /health, the UI loads, experiments and metrics all
    work, and only the first artifact upload fails. By then the deploy has
    reported success and the notebook looks at fault.
    """
    if _empty(c.mlflow_db_password):
        raise ServiceEnvError(
            "MLflow enabled but MLFLOW_DB_PASSWORD is empty — "
            "`tofu apply` in tofu/stack generates "
            "random_password.mlflow_db_password and the same run pushes it to "
            "Infisical; an empty value here means one of those did not "
            "complete, so check both steps in this run's log. Aborting to "
            "avoid a restart-looping Postgres container with no auth.",
        )
    r2 = {
        "R2_ENDPOINT": c.r2_data_endpoint or "",
        "R2_ACCESS_KEY": c.r2_data_access_key or "",
        "R2_SECRET_KEY": c.r2_data_secret_key or "",
        "R2_BUCKET": c.r2_data_bucket or "",
    }
    if missing := sorted(k for k, v in r2.items() if _empty(v)):
        raise ServiceEnvError(
            "MLflow enabled but the R2 data bucket is not fully configured — "
            f"missing {', '.join(missing)}. Rendering these empty would leave "
            "`--artifacts-destination s3:///mlflow`, which the tracking server "
            "accepts at startup and only fails on at the first artifact "
            "upload, long after the deploy reports success. Configure the R2 "
            "data bucket or disable MLflow.",
        )
    domain_host = service_host("mlflow", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            "MLFLOW_DB_PASSWORD": c.mlflow_db_password or "",
            "MLFLOW_DOMAIN": domain_host,
            **r2,
        },
    )


def _render_temporal(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Temporal: one secret, the dedicated Postgres password.

    It reaches three containers from one ``.env``: ``temporal-db`` sets it as
    the superuser password on first init, ``temporal-schema-setup`` uses it
    to create and migrate both databases, and ``temporal`` connects with it.

    Fail-fast on an empty value. The compose file reads it as
    ``${TEMPORAL_DB_PASSWORD:?...}``, so an empty one would already stop
    ``docker compose up`` -- but with a compose interpolation error the
    operator has to trace back, where this names the tofu output.

    0o600: the file holds a database superuser password in cleartext.

    No domain is rendered. The Web UI calls its own server on the same origin
    it was loaded from, and its CSRF middleware only consults the CORS
    allow-list for cross-site requests (``server/server/csrf/sec_fetch_site.go``
    in temporalio/ui v2.54.1), so the public hostname never needs to be
    configured. Measured against a local stack: a POST to the terminate
    endpoint with ``Host``/``Origin`` set to a public hostname and
    ``Sec-Fetch-Site: same-origin`` returned 200 and closed the workflow; the
    same request marked ``cross-site`` from another origin returned 403.
    """
    if _empty(c.temporal_db_password):
        raise ServiceEnvError(
            "Temporal enabled but TEMPORAL_DB_PASSWORD is empty — "
            "`tofu apply` in tofu/stack generates "
            "random_password.temporal_db_password and the same run pushes it "
            "to Infisical; an empty value here means one of those did not "
            "complete, so check both steps in this run's log.",
        )
    return RenderedEnv(
        env_vars={"TEMPORAL_DB_PASSWORD": c.temporal_db_password or ""},
        mode=0o600,
    )


_HEX_64 = re.compile(r"[0-9a-f]{64}")


def _render_langfuse(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Langfuse: LLM observability. Four dedicated stores, R2 for blobs.

    Everything the web and worker containers need arrives through this file:
    the three store passwords (Postgres, ClickHouse, Redis), the three
    application secrets (NEXTAUTH_SECRET, SALT, ENCRYPTION_KEY), the headless
    initialisation of admin user + org + project + API key pair, the public
    URL, and the R2 block.

    **Why every value is fail-fast rather than rendered empty.** Each empty
    value fails somewhere other than here, and most of them late:

    - An empty store password crashes that store's first-start init, and the
      web container then restart-loops on its migrations.
    - ``SALT`` is a required string in Langfuse's web env schema
      (``web/src/env.mjs``), which is validated when the server starts.
    - ``LANGFUSE_INIT_USER_EMAIL`` or ``_PASSWORD`` empty: the initialiser
      logs a warning and creates no user. With sign-up disabled, which this
      stack does, that is a Langfuse with no way in at all.
    - An incomplete R2 block: ``LANGFUSE_S3_EVENT_UPLOAD_BUCKET`` is mandatory
      upstream, and ingestion writes every event there before processing it.

    **ENCRYPTION_KEY is checked for shape, not only presence.** Langfuse
    validates exactly 64 characters and documents 256-bit hex; the Tofu
    resource is ``random_id.langfuse_encryption_key.hex``, which produces
    lower-case hex. Anything else here means the value came from somewhere
    other than that resource, and the container would refuse to start.

    ``mode=0o600``: the file carries an admin password, a project secret key
    and R2 credentials in cleartext -- the same reason _render_influxdb
    restricts its own.
    """
    required = {
        "LANGFUSE_DB_PASSWORD": c.langfuse_db_password,
        "LANGFUSE_CLICKHOUSE_PASSWORD": c.langfuse_clickhouse_password,
        "LANGFUSE_REDIS_PASSWORD": c.langfuse_redis_password,
        "LANGFUSE_NEXTAUTH_SECRET": c.langfuse_nextauth_secret,
        "LANGFUSE_SALT": c.langfuse_salt,
        "LANGFUSE_ENCRYPTION_KEY": c.langfuse_encryption_key,
        "LANGFUSE_ADMIN_PASSWORD": c.langfuse_admin_password,
        "LANGFUSE_PUBLIC_KEY": c.langfuse_public_key,
        "LANGFUSE_SECRET_KEY": c.langfuse_secret_key,
    }
    if missing := sorted(k for k, v in required.items() if _empty(v)):
        raise ServiceEnvError(
            f"Langfuse enabled but {', '.join(missing)} empty — `tofu apply` in "
            "tofu/stack generates these (random_password.langfuse_* / "
            "random_id.langfuse_encryption_key / random_uuid.langfuse_*) and "
            "the same run pushes them to Infisical /langfuse; an empty value "
            "here means one of those did not complete, so check both steps in "
            "this run's log. Aborting to avoid a Langfuse whose stores fail "
            "their first-start init.",
        )
    if not _HEX_64.fullmatch(c.langfuse_encryption_key or ""):
        # Deliberately says nothing about the value itself -- not its length,
        # not a prefix -- because this message lands in a public workflow log.
        raise ServiceEnvError(
            "Langfuse enabled but LANGFUSE_ENCRYPTION_KEY is not 64 lower-case "
            "hex characters. Langfuse validates this at startup and the web "
            "container would exit. The value should come from "
            "random_id.langfuse_encryption_key.hex in tofu/stack.",
        )
    if _empty(e.admin_email):
        raise ServiceEnvError(
            "Langfuse enabled but the admin email is empty — it becomes "
            "LANGFUSE_INIT_USER_EMAIL. Langfuse's initialiser creates no user "
            "without it, and with sign-up disabled that leaves no way to log "
            "in. Set admin_email in config.tfvars.",
        )
    r2 = {
        "R2_ENDPOINT": c.r2_data_endpoint or "",
        "R2_ACCESS_KEY": c.r2_data_access_key or "",
        "R2_SECRET_KEY": c.r2_data_secret_key or "",
        "R2_BUCKET": c.r2_data_bucket or "",
    }
    if missing_r2 := sorted(k for k, v in r2.items() if _empty(v)):
        raise ServiceEnvError(
            "Langfuse enabled but the R2 data bucket is not fully configured — "
            f"missing {', '.join(missing_r2)}. Langfuse writes every ingested "
            "event to blob storage before processing it, so without a bucket "
            "the UI would load and every trace would fail to ingest. Configure "
            "the R2 data bucket or disable Langfuse.",
        )
    domain_host = service_host("langfuse", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            **{k: v or "" for k, v in required.items()},
            "LANGFUSE_ADMIN_EMAIL": e.admin_email or "",
            "LANGFUSE_ADMIN_NAME": c.admin_username or DEFAULT_ADMIN_USERNAME,
            "LANGFUSE_URL": f"https://{domain_host}",
            **r2,
        },
        mode=0o600,
    )


def _render_keycloak(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Keycloak: dedicated Postgres, a throwaway bootstrap admin, the hostname.

    ``KEYCLOAK_DOMAIN`` becomes ``KC_HOSTNAME=https://<host>`` in the compose
    file, which is the ``iss`` claim of every token this server signs and the
    base of every redirect it issues. Composed via ``service_host`` so
    multi-tenant forks with ``subdomain_separator='-'`` get the flat hostname,
    as Lakekeeper and MLflow do.

    **The admin password is deliberately not rendered.** Keycloak creates a
    *temporary* admin from ``KC_BOOTSTRAP_ADMIN_*`` and keeps those values in
    the container environment for its whole lifetime. So the container gets
    ``KEYCLOAK_BOOTSTRAP_PASSWORD`` for the throwaway ``nexus-bootstrap``
    account, and :func:`nexus_deploy.services.render_keycloak_hook` creates the
    permanent admin with ``keycloak_admin_password`` and deletes the bootstrap
    account. The password Infisical lists is then never in the container, and
    the one that is unlocks an account that no longer exists.

    ``keycloak_admin_password`` is still required here even though it is not
    written: without it the hook cannot create the permanent admin, and a fresh
    realm would be left with only an account whose password is in no vault.
    Failing before ``compose up`` keeps Keycloak from bootstrapping at all.

    Four fail-fast guards. The compose file uses ``${VAR:?...}`` for the values
    it reads, so an empty one would stop the container rather than start it
    wrong -- but failing here names the cause, while failing there produces a
    compose error the operator has to trace back.

    The domain guard exists because ``service_host`` returns the bare prefix
    for an empty domain. That is non-empty, so ``:?`` would not catch it, and
    Keycloak would start with ``https://keycloak`` as its issuer: healthy,
    and wrong in every token and redirect.

    The .env is ``0o600``: it holds the database and bootstrap passwords in
    cleartext, the same reason ``_render_influxdb`` restricts its own.
    """
    missing = [
        name
        for name, value in (
            ("KEYCLOAK_DB_PASSWORD", c.keycloak_db_password),
            ("KEYCLOAK_ADMIN_PASSWORD", c.keycloak_admin_password),
            ("KEYCLOAK_BOOTSTRAP_PASSWORD", c.keycloak_bootstrap_password),
        )
        if _empty(value)
    ]
    if missing:
        raise ServiceEnvError(
            f"Keycloak enabled but {', '.join(missing)} empty — "
            "`tofu apply` in tofu/stack generates "
            "random_password.keycloak_db_password, "
            "random_password.keycloak_admin_password and "
            "random_password.keycloak_bootstrap_password; an empty value here "
            "means that step did not complete, so check it in this run's log.",
        )
    if _empty(e.domain):
        raise ServiceEnvError(
            "Keycloak enabled but DOMAIN is empty — the hostname would render "
            "as `https://keycloak`, which Keycloak accepts at startup and then "
            "writes into the issuer of every token it signs.",
        )
    domain_host = service_host("keycloak", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            "KEYCLOAK_DB_PASSWORD": c.keycloak_db_password or "",
            "KEYCLOAK_BOOTSTRAP_PASSWORD": c.keycloak_bootstrap_password or "",
            "KEYCLOAK_DOMAIN": domain_host,
        },
        mode=0o600,
    )


def _render_airflow(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Apache Airflow: dedicated Postgres, FAB admin login, shared keys.

    Every value is required, and the compose file reads each with
    ``${VAR:?...}``, so an empty one would stop ``docker compose up`` rather
    than start Airflow wrong. Failing here instead names the tofu output the
    value comes from, where the compose error only names the variable.

    The three keys are not interchangeable with a fresh random value per
    container: the JWT secret signs the tokens the scheduler's task processes
    present to the api-server's Execution API, the API secret key signs
    sessions, and the Fernet key encrypts every connection password stored
    in the metadata database. No container reads this ``.env``: Compose
    interpolates it at ``up`` time and injects the values into the shared
    container environment, which is why a changed value needs the whole stack
    recreated rather than one container restarted.

    ``AIRFLOW_BASE_URL`` is composed via ``service_host`` so a fork with
    ``subdomain_separator='-'`` gets the hostname its tunnel actually serves.
    The empty-domain guard below exists because ``service_host`` returns the
    bare prefix in that case. ``https://airflow`` is non-empty, so the compose
    file's ``:?`` would not catch it — the same hole ``_render_keycloak``
    guards for its issuer.

    ``AIRFLOW_ADMIN_EMAIL`` is required because FAB's ``users create`` takes
    no user without one, and ``airflow-init`` would then exit non-zero and
    hold back the whole stack.

    Mode 0o600: the file holds the admin password and the Fernet key in
    cleartext.
    """
    required = {
        "AIRFLOW_ADMIN_PASSWORD": ("airflow_admin_password", c.airflow_admin_password),
        "AIRFLOW_DB_PASSWORD": ("airflow_db_password", c.airflow_db_password),
        "AIRFLOW_JWT_SECRET": ("airflow_jwt_secret", c.airflow_jwt_secret),
        "AIRFLOW_API_SECRET_KEY": ("airflow_api_secret_key", c.airflow_api_secret_key),
        "AIRFLOW_FERNET_KEY": ("airflow_fernet_key", c.airflow_fernet_key),
    }
    if missing := [f"{k} (tofu output `{out}`)" for k, (out, v) in required.items() if _empty(v)]:
        raise ServiceEnvError(
            f"Airflow enabled but {', '.join(missing)} empty — `tofu apply` in "
            "tofu/stack generates these; an empty value means that step did not "
            "complete in this run. Refusing to write an .env the compose file "
            "would reject.",
        )
    if _empty(e.admin_email):
        raise ServiceEnvError(
            "Airflow enabled but ADMIN_EMAIL is empty — the FAB admin user "
            "cannot be created without an email, so airflow-init would fail "
            "and no Airflow component would start.",
        )
    if _empty(e.domain):
        raise ServiceEnvError(
            "Airflow enabled but DOMAIN is empty — AIRFLOW__API__BASE_URL would "
            "render as `https://airflow`, which the API server accepts at startup "
            "and then writes into every link it builds and every redirect it "
            "issues, so the UI comes up healthy and unusable from a browser.",
        )
    base_host = service_host("airflow", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            **{k: v or "" for k, (_, v) in required.items()},
            "AIRFLOW_ADMIN_USERNAME": c.admin_username or DEFAULT_ADMIN_USERNAME,
            "AIRFLOW_ADMIN_EMAIL": e.admin_email or "",
            "AIRFLOW_BASE_URL": f"https://{base_host}",
        },
        mode=0o600,
    )


def _render_unity_catalog(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Unity Catalog: Postgres metastore, plus R2 for the credential generator.

    Everything here reaches the container as an environment variable and is
    turned into a config file by ``stacks/unity-catalog/entrypoint.sh``. No
    sidecar, and no config bind mount — the reasoning is in that script's
    header, and it is the same inode-pinning bug ``_render_spark`` below
    works around by mounting a directory. Unity Catalog cannot use that fix:
    ``etc/conf`` also holds the token-signing keys.

    ``R2_ACCOUNT_ID`` is derived from the endpoint rather than carried as its
    own config field. Cloudflare builds the S3 endpoint as
    ``https://<account id>.r2.cloudflarestorage.com``
    (``tofu/stack/outputs.tf`` composes it exactly that way), so the account id
    is the first host label. Adding a field would mean two sources that can
    disagree, and nothing would notice which one was wrong.

    The R2 block is optional: a deployment with no data bucket still gets a
    working catalog for managed metadata, and the entrypoint says so on
    stderr. The DB password is not optional — an empty one leaves Postgres
    initialising with no auth and restart-looping, so it fails here instead.
    """
    if _empty(c.unity_catalog_db_password):
        raise ServiceEnvError(
            "Unity Catalog enabled but UNITY_CATALOG_DB_PASSWORD is empty — "
            "`tofu apply` in tofu/stack generates "
            "random_password.unity_catalog_db_password and the same run pushes "
            "it to Infisical; an empty value here means one of those did not "
            "complete, so check both steps in this run's log. Aborting to "
            "avoid a restart-looping Postgres container with no auth.",
        )
    del e  # not used; signature uniform across renderers

    endpoint = c.r2_data_endpoint or ""
    # Only the host's first label, and only when the endpoint is the shape
    # Cloudflare documents. Anything else yields an empty account id, which
    # makes the entrypoint refuse the R2 block outright rather than sign JWTs
    # with a subject that R2 will reject at vend time — a failure that would
    # otherwise surface as an opaque 403 during a CREATE TABLE.
    account_id = ""
    host = endpoint.split("://", 1)[-1].split("/", 1)[0]
    if host.endswith(".r2.cloudflarestorage.com"):
        account_id = host.split(".", 1)[0]

    return RenderedEnv(
        env_vars={
            "UNITY_CATALOG_DB_PASSWORD": c.unity_catalog_db_password or "",
            "R2_DATA_BUCKET": c.r2_data_bucket or "",
            "R2_ACCOUNT_ID": account_id,
            # The host verbatim, not rebuilt from the account id. Cloudflare
            # also serves jurisdiction-bound endpoints
            # (<account>.eu.r2.cloudflarestorage.com), and the generator signs
            # this as the JWT audience — a reconstructed host would drop the
            # jurisdiction label and mint tokens R2 refuses, with a signature
            # that verifies locally.
            "R2_DATA_ENDPOINT_HOST": host if account_id else "",
            "R2_DATA_ACCESS_KEY": c.r2_data_access_key or "",
            "R2_DATA_SECRET_KEY": c.r2_data_secret_key or "",
        },
    )


def _render_nussknacker(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Nussknacker: replace the five shipped demo accounts.

    The image's own ``users.conf`` defines admin/admin, reader/reader,
    writer/writer, deployer/deployer and demo/demo -- five accounts whose
    password equals their username, one of them the literal ``admin``
    that CLAUDE.md forbids. Pointing ``AUTHENTICATION_USERS_FILE`` at a
    rendered file replaces all of them at once: measured against the
    image, ``admin:admin`` then answers 401 and only this account works.

    The file has to be *rendered* rather than committed with a
    ``${VAR}`` placeholder. Nussknacker parses it without environment
    substitution and exits 1 during startup if it finds one -- also
    measured, from the container's own stack trace at
    ``AuthenticationConfiguration.usersOpt``.

    Mode 0o600: the password is in cleartext here, the same reason
    _render_sftpgo restricts its own file. The container bind-mounts it
    read-only.

    No env_vars: everything else this service needs is static and lives
    in the compose file. The .env exists only so the sidecar has
    somewhere to be written alongside.
    """
    if _empty(c.nussknacker_admin_password):
        raise ServiceEnvError(
            "Nussknacker enabled but NUSSKNACKER_ADMIN_PASSWORD is empty -- "
            "it comes from the tofu output `nussknacker_admin_password`. "
            "Starting without it would fall back to the image's demo "
            "accounts, one of which is admin/admin."
        )
    password = c.nussknacker_admin_password or ""
    users_conf = (
        "# Generated by nexus_deploy service_env._render_nussknacker.\n"
        "# Replaces the five demo accounts shipped in the image, whose\n"
        "# passwords equal their usernames. Do not edit by hand: this file\n"
        "# is rewritten on every deploy.\n"
        "users: [\n"
        "  {\n"
        '    identity: "nexus-nussknacker"\n'
        # json.dumps, not an f-string in quotes. HOCON quoted strings
        # escape like JSON, so a password containing " or \\ would end
        # the string early and produce a file that either fails to parse
        # or silently authenticates something other than the password.
        # `random_password.nussknacker_admin` sets `special = false`
        # today, so this cannot happen -- but that is a coupling across
        # two files, and one call costs less than relying on it.
        f"    password: {json.dumps(password)}\n"
        '    roles: ["Admin"]\n'
        "  }\n"
        "]\n"
        "\n"
        "rules: [\n"
        '  { role: "Admin", isAdmin: true }\n'
        "]\n"
    )
    return RenderedEnv(
        env_vars={},
        sidecars=(SidecarFile(relative_path="users.conf", content=users_conf, mode=0o600),),
        mode=0o600,
    )


def _render_influxdb(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """InfluxDB: time-series database. Two secrets, and both are required.

    The password signs in to the web UI; the token is what Telegraf and
    every API client presents. They are separate so that rotating one
    does not invalidate the other.

    Fail-fast on either being empty. The compose file uses `${VAR:?...}`
    for both, so an empty value would stop the container rather than
    start it wrong -- but failing here names the cause, while failing
    there produces a compose error the operator has to trace back.

    An empty token would be worse than a weak one: `DOCKER_INFLUXDB_INIT`
    setup mode accepts it, and the resulting instance has an admin token
    that is the empty string.
    """
    if _empty(c.influxdb_admin_password):
        raise ServiceEnvError(
            "InfluxDB enabled but INFLUXDB_ADMIN_PASSWORD is empty -- "
            "it comes from the tofu output `influxdb_admin_password`."
        )
    if _empty(c.influxdb_admin_token):
        raise ServiceEnvError(
            "InfluxDB enabled but INFLUXDB_ADMIN_TOKEN is empty -- "
            "it comes from the tofu output `influxdb_admin_token`."
        )
    return RenderedEnv(
        env_vars={
            "INFLUXDB_ADMIN_PASSWORD": c.influxdb_admin_password or "",
            "INFLUXDB_ADMIN_TOKEN": c.influxdb_admin_token or "",
        },
        # 0o600: the file holds an admin password and an API token in
        # cleartext, the same reason _render_sftpgo restricts its own.
        mode=0o600,
    )


def _render_mongodb(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """MongoDB + mongo-express. Two secrets, and both are required.

    The root password is the wire-protocol credential for `nexus-mongodb`
    and is also embedded in mongo-express's connection URL. The session
    secret signs mongo-express's session cookie; the image's own default
    is the literal string `secret`.

    Fail-fast on either being empty. The compose file uses `${VAR:?...}`
    for both, so an empty value would stop the stack rather than start it
    wrong -- but failing here names the tofu output, while failing there
    produces a compose interpolation error the operator has to trace back.
    """
    if _empty(c.mongodb_root_password):
        raise ServiceEnvError(
            "MongoDB enabled but MONGODB_ROOT_PASSWORD is empty -- "
            "it comes from the tofu output `mongodb_root_password`."
        )
    if _empty(c.mongodb_express_session_secret):
        raise ServiceEnvError(
            "MongoDB enabled but MONGODB_EXPRESS_SESSION_SECRET is empty -- "
            "it comes from the tofu output `mongodb_express_session_secret`."
        )
    return RenderedEnv(
        env_vars={
            "MONGODB_ROOT_PASSWORD": c.mongodb_root_password or "",
            "MONGODB_EXPRESS_SESSION_SECRET": c.mongodb_express_session_secret or "",
        },
        # 0o600: the file holds the root password in cleartext, the same
        # reason _render_influxdb and _render_sftpgo restrict their own.
        mode=0o600,
    )


_NEO4J_PASSWORD_RE = re.compile(r"[A-Za-z0-9]+")
# Neo4j's `dbms.security.auth_minimum_password_length` default, read with
# SHOW SETTINGS on neo4j:2026.08.1-community.
_NEO4J_MIN_PASSWORD_LENGTH = 8


def _render_neo4j(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Neo4j: one secret, the password of ``nexus-neo4j``.

    The key is ``NEXUS_NEO4J_PASSWORD`` rather than anything ``NEO4J_*``.
    The official image turns every ``NEO4J_*`` variable it sees into a
    ``neo4j.conf`` setting and refuses to start on one it does not know --
    measured with ``NEO4J_PASSWORD``: ``Unrecognized setting. No declared
    setting with name: PASSWORD``. The compose file reads this key for
    interpolation only, and has no ``env_file``, so the name is doubly safe.

    Fail-fast on an empty value, and on anything other than letters and
    digits. :func:`nexus_deploy.services.render_neo4j_hook` builds a
    ``CREATE USER`` statement with the password inside a Cypher string
    literal; ``random_password.neo4j_admin`` has ``special = false``, so a
    quote or backslash cannot arrive from OpenTofu -- this check makes that
    an enforced property instead of an assumption about another file. The
    message names the rule, never the value.
    """
    del e
    if _empty(c.neo4j_admin_password):
        raise ServiceEnvError(
            "Neo4j enabled but NEO4J_ADMIN_PASSWORD is empty -- "
            "it comes from the tofu output `neo4j_admin_password`."
        )
    password = c.neo4j_admin_password or ""
    if len(password) < _NEO4J_MIN_PASSWORD_LENGTH:
        # Measured on the pinned image: NEO4J_AUTH with a 7-character
        # password exits the container with "Invalid value for password.
        # The minimum password length is 8 characters." Failing here names
        # the cause before a deploy reports a crash-looping container.
        raise ServiceEnvError(
            f"Neo4j enabled but NEO4J_ADMIN_PASSWORD is shorter than "
            f"{_NEO4J_MIN_PASSWORD_LENGTH} characters -- Neo4j refuses it at startup "
            "(dbms.security.auth_minimum_password_length)."
        )
    if not _NEO4J_PASSWORD_RE.fullmatch(password):
        raise ServiceEnvError(
            "Neo4j enabled but NEO4J_ADMIN_PASSWORD contains characters other "
            "than letters and digits -- the admin-setup hook embeds it in a "
            "Cypher string literal. `random_password.neo4j_admin` must keep "
            "`special = false`."
        )
    return RenderedEnv(
        env_vars={"NEXUS_NEO4J_PASSWORD": password},
        # 0o600: the file holds the database admin password in cleartext.
        mode=0o600,
    )


def _render_qdrant(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Qdrant: vector database. One secret -- the API key that gates every
    REST and gRPC endpoint except the health probes.

    Fail-fast guard, and a stricter one than most: an empty key is not an
    error to Qdrant. Measured on v1.19.1, ``QDRANT__SERVICE__API_KEY=""``
    logs a warning, is treated as unset, and the instance then answers
    without authentication. The compose file's ``${QDRANT_API_KEY:?}``
    would also stop it, but failing here names the tofu output instead of
    leaving a compose interpolation error to trace back.
    """
    if _empty(c.qdrant_api_key):
        raise ServiceEnvError(
            "Qdrant enabled but QDRANT_API_KEY is empty -- it comes from the "
            "tofu output `qdrant_api_key` (random_password.qdrant_api_key). "
            "Aborting rather than starting Qdrant, which treats an empty key "
            "as no authentication at all.",
        )
    return RenderedEnv(
        env_vars={"QDRANT_API_KEY": c.qdrant_api_key or ""},
        # 0o600: the file holds the only credential in front of every
        # collection, in cleartext -- same reason as _render_influxdb.
        mode=0o600,
    )


def _langflow_key_is_usable(key: str) -> bool:
    """Whether Langflow 1.13.0's ``ensure_fernet_key`` yields a working
    Fernet key from ``key``.

    Under 32 characters Langflow hashes the key, so any value works. From
    32 on it pads the string to a multiple of 4 and hands it to Fernet as
    a url-safe base64 key, which must decode to exactly 32 bytes: 43
    characters do, 48 decode to 36 and every credential save fails.
    """
    if len(key) < 32:
        return True
    padded = key + "=" * (-len(key) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded)
    except ValueError:  # binascii.Error is a ValueError
        return False
    return len(decoded) == 32


def _render_langflow(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Langflow: the superuser it creates on first start, and the key it
    encrypts stored credentials with.

    The login is the stack user's email (``stack_user_email``), the same
    value Infisical's ``langflow/LANGFLOW_USERNAME`` holds. Langflow raises
    at startup when auto-login is off and the superuser password is empty,
    so an empty value fails here, naming the tofu output, rather than as a
    crash-looping container.
    """
    required = {
        "LANGFLOW_SUPERUSER_PASSWORD": c.langflow_superuser_password,
        "LANGFLOW_SECRET_KEY": c.langflow_secret_key,
        "LANGFLOW_SUPERUSER": stack_user_email(e),
    }
    if missing := sorted(k for k, v in required.items() if _empty(v)):
        raise ServiceEnvError(
            f"Langflow enabled but {', '.join(missing)} empty -- the passwords "
            "come from the tofu outputs `langflow_superuser_password` and "
            "`langflow_secret_key`, the login from admin_email or the stack "
            "user's email in config.tfvars. Aborting rather than starting a "
            "Langflow that refuses to boot without a superuser password.",
        )
    if not _langflow_key_is_usable(c.langflow_secret_key or ""):
        raise ServiceEnvError(
            "Langflow enabled but LANGFLOW_SECRET_KEY is not a key Langflow can "
            "use: from 32 characters on it must be url-safe base64 decoding to "
            "32 bytes (43 alphanumeric characters do). The tofu resource "
            "`random_password.langflow_secret_key` generates one. Aborting "
            "rather than starting a Langflow that cannot save a credential.",
        )
    return RenderedEnv(env_vars={k: v or "" for k, v in required.items()}, mode=0o600)


def _render_label_studio(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Label Studio: the admin it creates on first start, and its public
    URL.

    The public URL matters behind the tunnel. Django checks a login POST's
    Origin against ``CSRF_TRUSTED_ORIGINS``, and Label Studio sets no
    forwarded-proto handling, so without the https origin listed here every
    login through Cloudflare would end in a 403.
    """
    required = {
        "LABEL_STUDIO_USERNAME": stack_user_email(e),
        "LABEL_STUDIO_PASSWORD": c.label_studio_admin_password,
        "LABEL_STUDIO_USER_TOKEN": c.label_studio_user_token,
    }
    if missing := sorted(k for k, v in required.items() if _empty(v)):
        raise ServiceEnvError(
            f"Label Studio enabled but {', '.join(missing)} empty -- the "
            "password and token come from the tofu outputs "
            "`label_studio_admin_password` and `label_studio_user_token`, the "
            "login from admin_email or the stack user's email in "
            "config.tfvars. Aborting: with sign-up disabled, Label Studio "
            "would come up with no account anyone can log in with.",
        )
    if _empty(e.domain):
        raise ServiceEnvError(
            "Label Studio enabled but DOMAIN is empty -- it builds "
            "LABEL_STUDIO_HOST and CSRF_TRUSTED_ORIGINS, without which every "
            "login through the tunnel is refused with a CSRF 403.",
        )
    url = f"https://{service_host('label-studio', e.domain or '', e.subdomain_separator)}"
    return RenderedEnv(
        env_vars={
            **{k: v or "" for k, v in required.items()},
            "LABEL_STUDIO_URL": url,
        },
        mode=0o600,
    )


def _render_memgraph(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Memgraph: the password of the ``nexus-memgraph`` account.

    Memgraph creates that account from ``MEMGRAPH_USER`` /
    ``MEMGRAPH_PASSWORD`` on the first start with an empty data directory.
    Without a password it would start with no user at all, which Memgraph
    treats as authentication off.
    """
    if _empty(c.memgraph_password):
        raise ServiceEnvError(
            "Memgraph enabled but MEMGRAPH_PASS is empty -- it comes from the "
            "tofu output `memgraph_password` (random_password.memgraph). "
            "Aborting rather than starting Memgraph with no user, which "
            "leaves it open to every container on app-network.",
        )
    return RenderedEnv(env_vars={"MEMGRAPH_PASSWORD": c.memgraph_password or ""}, mode=0o600)


def _render_ollama(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Ollama stack: the Open WebUI admin it creates on first start.

    Sign-up is disabled in the compose file, so without an admin from here
    nobody could log in at all -- an empty value fails the deploy rather
    than starting a chat UI with no way in.
    """
    required = {
        "OPEN_WEBUI_ADMIN_EMAIL": stack_user_email(e),
        "OPEN_WEBUI_ADMIN_PASSWORD": c.open_webui_admin_password,
        "OPEN_WEBUI_SECRET_KEY": c.open_webui_secret_key,
    }
    if missing := sorted(k for k, v in required.items() if _empty(v)):
        raise ServiceEnvError(
            f"Ollama enabled but {', '.join(missing)} empty -- the password and "
            "key come from the tofu outputs `open_webui_admin_password` and "
            "`open_webui_secret_key`, the email from admin_email or the stack "
            "user's email in config.tfvars. Aborting: Open WebUI has sign-up "
            "disabled, so it would come up with no account to log in with.",
        )
    url = f"https://{service_host('ollama', e.domain or '', e.subdomain_separator)}"
    return RenderedEnv(
        env_vars={**{k: v or "" for k, v in required.items()}, "OPEN_WEBUI_URL": url},
        mode=0o600,
    )


def _render_flowise(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Flowise: its database password, and the owner flowise-init registers.

    Flowise has no setting that creates an owner; the first registration
    becomes one and every later one is refused. An empty value here would
    leave flowise-init unable to claim the instance, and the first visitor
    would become owner instead -- so it fails the deploy.
    """
    required = {
        "FLOWISE_DB_PASSWORD": c.flowise_db_password,
        "FLOWISE_ADMIN_EMAIL": stack_user_email(e),
        "FLOWISE_ADMIN_PASSWORD": c.flowise_admin_password,
    }
    if missing := sorted(k for k, v in required.items() if _empty(v)):
        raise ServiceEnvError(
            f"Flowise enabled but {', '.join(missing)} empty -- the passwords "
            "come from the tofu outputs `flowise_db_password` and "
            "`flowise_admin_password`, the email from admin_email or the stack "
            "user's email in config.tfvars. Aborting rather than leaving the "
            "Flowise owner to whoever registers first.",
        )
    url = f"https://{service_host('flowise', e.domain or '', e.subdomain_separator)}"
    return RenderedEnv(
        env_vars={**{k: v or "" for k, v in required.items()}, "FLOWISE_URL": url},
        mode=0o600,
    )


def _render_open_notebook(
    c: NexusConfig, e: BootstrapEnv, *, crawl4ai_enabled: bool = False
) -> RenderedEnv:
    """Open Notebook: its shared password, the key for stored provider
    credentials, the SurrealDB password, the public URL the browser
    calls the API at, and the Crawl4AI stack when it is deployed.

    The password matters most: without OPEN_NOTEBOOK_PASSWORD Open
    Notebook runs with authentication off and does not warn.

    CRAWL4AI_API_URL points content-core's URL extraction at the
    ``crawl4ai`` stack over app-network. It is set only when that stack
    is enabled; empty, the "auto" engine chain (jina, crawl4ai, simple)
    falls past Crawl4AI instead of waiting on a container that is not
    there. The stack has no token, so none is set.
    """
    required = {
        "OPEN_NOTEBOOK_PASSWORD": c.open_notebook_password,
        "OPEN_NOTEBOOK_ENCRYPTION_KEY": c.open_notebook_encryption_key,
        "OPEN_NOTEBOOK_DB_PASSWORD": c.open_notebook_db_password,
    }
    if missing := sorted(k for k, v in required.items() if _empty(v)):
        raise ServiceEnvError(
            f"Open Notebook enabled but {', '.join(missing)} empty -- they come "
            "from the tofu outputs `open_notebook_password`, "
            "`open_notebook_encryption_key` and `open_notebook_db_password`. "
            "Aborting: without the password Open Notebook runs with "
            "authentication off.",
        )
    url = f"https://{service_host('open-notebook', e.domain or '', e.subdomain_separator)}"
    return RenderedEnv(
        env_vars={
            **{k: v or "" for k, v in required.items()},
            "OPEN_NOTEBOOK_URL": url,
            "CRAWL4AI_API_URL": "http://crawl4ai:11235" if crawl4ai_enabled else "",
        },
        mode=0o600,
    )


def _render_nifi(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """NiFi: its single-user login, the flow's sensitive-properties key,
    and the host names it may be reached under.

    NIFI_PROXY_HOSTS is the public host: NiFi refuses (421) a request whose
    X-ProxyHost is not on that list, and nifi-proxy passes the tunnel's
    Host through as X-ProxyHost. NiFi also falls back to a random login on
    a password under 12 characters, so a short one fails here instead.
    """
    required = {
        "NIFI_USERNAME": stack_user_email(e),
        "NIFI_PASSWORD": c.nifi_password,
        "NIFI_SENSITIVE_PROPS_KEY": c.nifi_sensitive_props_key,
    }
    if missing := sorted(k for k, v in required.items() if _empty(v)):
        raise ServiceEnvError(
            f"NiFi enabled but {', '.join(missing)} empty -- the password and key "
            "come from the tofu outputs `nifi_password` and "
            "`nifi_sensitive_props_key`, the username from admin_email or the "
            "stack user's email in config.tfvars.",
        )
    if any(len(v or "") < 12 for v in (c.nifi_password, c.nifi_sensitive_props_key)):
        raise ServiceEnvError(
            "NiFi needs NIFI_PASS and NIFI_SENSITIVE_PROPS_KEY of at least 12 "
            "characters; with a shorter password it silently replaces the login "
            "with a random one that only appears in its log.",
        )
    host = service_host("nifi", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={**{k: v or "" for k, v in required.items()}, "NIFI_PROXY_HOSTS": host},
        mode=0o600,
    )


def _non_alnum(values: dict[str, str | None]) -> list[str]:
    """Names of the values that are not plain ASCII letters and digits.

    For secrets that land inside a connection URL, a JSON body built with
    printf, or an unquoted config line. Every one of them comes from a
    ``random_password`` with ``special = false``; this keeps that coupling
    from failing silently if one ever changes. Returns names only, never
    values, because the caller's message lands in a public log.
    """
    return sorted(k for k, v in values.items() if not ((v or "").isascii() and (v or "").isalnum()))


def _render_bytebase(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Bytebase: its database password, its external URL, and the admin.

    The first account to sign up becomes the workspace admin. bytebase-init
    claims it with these values; empty ones would leave the admin to
    whoever opens the page first, so they fail the deploy.
    """
    required = {
        "BYTEBASE_DB_PASSWORD": c.bytebase_db_password,
        "BYTEBASE_ADMIN_EMAIL": stack_user_email(e),
        "BYTEBASE_ADMIN_PASSWORD": c.bytebase_admin_password,
    }
    if missing := sorted(k for k, v in required.items() if _empty(v)):
        raise ServiceEnvError(
            f"Bytebase enabled but {', '.join(missing)} empty -- the passwords "
            "come from the tofu outputs `bytebase_db_password` and "
            "`bytebase_admin_password`, the email from admin_email or the stack "
            "user's email in config.tfvars. Aborting rather than leaving the "
            "Bytebase admin to whoever signs up first.",
        )
    # bytebase-init puts the email into a JSON string with printf; a quote,
    # backslash or whitespace would break the request. No real address in
    # admin_email or user_email has one.
    email = stack_user_email(e) or ""
    if any(ch in email for ch in '"\\') or any(ch.isspace() for ch in email):
        raise ServiceEnvError(
            "Bytebase enabled but the admin email contains a quote, backslash or "
            "whitespace, which bytebase-init cannot put into its sign-up request.",
        )
    local, _, domain = email.partition("@")
    if not local or "." not in domain:
        # Bytebase refuses such a sign-up, and bytebase-init would exit with
        # no admin claimed; failing here names the cause instead.
        raise ServiceEnvError(
            "Bytebase enabled but the admin email is not an address of the form "
            "name@domain -- check admin_email and the stack user's email in "
            "config.tfvars.",
        )
    # The database password sits inside PG_URL, the admin password inside
    # the JSON bytebase-init builds with printf.
    if bad := _non_alnum(
        {
            "BYTEBASE_DB_PASSWORD": c.bytebase_db_password,
            "BYTEBASE_ADMIN_PASSWORD": c.bytebase_admin_password,
        }
    ):
        raise ServiceEnvError(
            f"Bytebase enabled but {', '.join(bad)} not alphanumeric -- the "
            "database password goes into a connection URL and the admin password "
            "into a JSON body. Both should come from random_password with "
            "special = false.",
        )
    url = f"https://{service_host('bytebase', e.domain or '', e.subdomain_separator)}"
    return RenderedEnv(
        env_vars={**{k: v or "" for k, v in required.items()}, "BYTEBASE_URL": url},
        mode=0o600,
    )


def _render_hasura(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Hasura: its database password and the admin secret.

    Without HASURA_GRAPHQL_ADMIN_SECRET Hasura serves its whole API, schema
    changes included, to anyone who reaches it, so an empty secret fails
    the deploy.
    """
    required = {
        "HASURA_DB_PASSWORD": c.hasura_db_password,
        "HASURA_ADMIN_SECRET": c.hasura_admin_secret,
    }
    if missing := sorted(k for k, v in required.items() if _empty(v)):
        raise ServiceEnvError(
            f"Hasura enabled but {', '.join(missing)} empty -- they come from the "
            "tofu outputs `hasura_db_password` and `hasura_admin_secret`. "
            "Aborting rather than starting Hasura without an admin secret.",
        )
    if _non_alnum({"HASURA_DB_PASSWORD": c.hasura_db_password}):
        raise ServiceEnvError(
            "Hasura enabled but HASURA_DB_PASSWORD is not alphanumeric -- it goes "
            "into the database connection URL. It should come from "
            "random_password.hasura_db, which has special = false.",
        )
    return RenderedEnv(env_vars={k: v or "" for k, v in required.items()}, mode=0o600)


def _render_valkey(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Valkey: its requirepass. Without one, every container on app-network
    could read and write it."""
    if _empty(c.valkey_password):
        raise ServiceEnvError(
            "Valkey enabled but VALKEY_PASS is empty -- it comes from the tofu "
            "output `valkey_password` (random_password.valkey). Aborting rather "
            "than starting Valkey without a password.",
        )
    if _non_alnum({"VALKEY_PASSWORD": c.valkey_password}):
        raise ServiceEnvError(
            "Valkey enabled but VALKEY_PASS is not alphanumeric -- the container "
            "writes it unquoted into an ACL line, where a space or quote "
            "would change the config. It should come from random_password.valkey, "
            "which has special = false.",
        )
    return RenderedEnv(env_vars={"VALKEY_PASSWORD": c.valkey_password or ""}, mode=0o600)


def _require(stack: str, values: dict[str, str | None], why: str) -> None:
    """Fail the deploy when a required value is empty or not alphanumeric.

    Every value here comes from a ``random_password`` with
    ``special = false`` (or is an email checked separately), so a
    non-alphanumeric one means that coupling broke. The message names
    the keys, never their values, because it lands in a public log.
    """
    if missing := sorted(k for k, v in values.items() if _empty(v)):
        raise ServiceEnvError(
            f"{stack} enabled but {', '.join(missing)} empty -- they come from the "
            f"tofu outputs of the same name. Aborting rather than {why}.",
        )
    if bad := _non_alnum(values):
        raise ServiceEnvError(
            f"{stack} enabled but {', '.join(bad)} not alphanumeric -- they go into "
            "connection settings, a JSON body or an HTTP header, and should come "
            "from random_password with special = false.",
        )


def _admin_email(stack: str, e: BootstrapEnv) -> str:
    """The stack user's email, checked for the shape an init container needs:
    name@domain, and nothing that breaks a JSON string."""
    email = stack_user_email(e) or ""
    local, _, domain = email.partition("@")
    if (
        not local
        or "." not in domain
        or any(ch in email for ch in '"\\')
        or any(ch.isspace() for ch in email)
    ):
        raise ServiceEnvError(
            f"{stack} enabled but the admin email is empty or not a plain "
            "name@domain address -- check admin_email and the stack user's "
            "email in config.tfvars.",
        )
    return email


def _render_paradedb(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """ParadeDB: the ``nexus-paradedb`` superuser password. An empty one
    would let initdb create a superuser every container on app-network
    could log in as. Takes effect on first init only, like ``postgres``."""
    _require(
        "ParadeDB",
        {"PARADEDB_PASSWORD": c.paradedb_password},
        "initialising a superuser without a password",
    )
    return RenderedEnv(env_vars={"PARADEDB_PASSWORD": c.paradedb_password or ""}, mode=0o600)


def _render_docling(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Docling Serve: the API key. Without one the conversion API, which
    fetches any URL it is given, is open to every container on app-network."""
    _require("Docling", {"DOCLING_API_KEY": c.docling_api_key}, "serving the API without a key")
    return RenderedEnv(env_vars={"DOCLING_API_KEY": c.docling_api_key or ""}, mode=0o600)


def _render_lightdash(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Lightdash: database and S3 passwords, the encryption secret, the
    public URL and the admin lightdash-init claims.

    The first registration becomes the organization admin, so empty admin
    values would leave it to whoever opens the page first.
    """
    secrets = {
        "LIGHTDASH_DB_PASSWORD": c.lightdash_db_password,
        "LIGHTDASH_SECRET": c.lightdash_secret,
        "LIGHTDASH_S3_PASSWORD": c.lightdash_s3_password,
        "LIGHTDASH_ADMIN_PASSWORD": c.lightdash_admin_password,
    }
    _require("Lightdash", secrets, "leaving the Lightdash admin to whoever registers first")
    url = f"https://{service_host('lightdash', e.domain or '', e.subdomain_separator)}"
    return RenderedEnv(
        env_vars={
            **{k: v or "" for k, v in secrets.items()},
            "LIGHTDASH_ADMIN_EMAIL": _admin_email("Lightdash", e),
            "LIGHTDASH_URL": url,
        },
        mode=0o600,
    )


def _render_ray(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Ray: the auth token. Without one the dashboard API and the client
    port run arbitrary Python for anyone on app-network."""
    _require("Ray", {"RAY_AUTH_TOKEN": c.ray_auth_token}, "starting Ray without authentication")
    return RenderedEnv(env_vars={"RAY_AUTH_TOKEN": c.ray_auth_token or ""}, mode=0o600)


def _render_mathesar(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Mathesar: database password, Django secret key, the public host for
    ALLOWED_HOSTS, and the admin mathesar-init creates before the web server
    starts. Empty admin values would leave the first-run admin page open."""
    secrets = {
        "MATHESAR_DB_PASSWORD": c.mathesar_db_password,
        "MATHESAR_SECRET_KEY": c.mathesar_secret_key,
        "MATHESAR_ADMIN_PASSWORD": c.mathesar_admin_password,
    }
    _require("Mathesar", secrets, "leaving the Mathesar admin page open")
    return RenderedEnv(
        env_vars={
            **{k: v or "" for k, v in secrets.items()},
            "MATHESAR_ADMIN_EMAIL": _admin_email("Mathesar", e),
            "MATHESAR_HOST": service_host("mathesar", e.domain or "", e.subdomain_separator),
        },
        mode=0o600,
    )


def _render_dremio(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Dremio: the admin dremio-init claims as the first user. Empty values
    would leave that claim to whoever opens the page first."""
    _require(
        "Dremio",
        {"DREMIO_ADMIN_PASSWORD": c.dremio_admin_password},
        "leaving the Dremio admin to whoever opens the page first",
    )
    return RenderedEnv(
        env_vars={
            "DREMIO_ADMIN_PASSWORD": c.dremio_admin_password or "",
            "DREMIO_ADMIN_EMAIL": _admin_email("Dremio", e),
        },
        mode=0o600,
    )


def _render_anythingllm(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """AnythingLLM: the instance password and the JWT secret it signs
    sessions with. Without the password the whole instance, settings and
    provider keys included, is open to anyone past Cloudflare Access."""
    secrets = {
        "ANYTHINGLLM_PASSWORD": c.anythingllm_password,
        "ANYTHINGLLM_JWT_SECRET": c.anythingllm_jwt_secret,
    }
    _require("AnythingLLM", secrets, "starting AnythingLLM without a password")
    return RenderedEnv(env_vars={k: v or "" for k, v in secrets.items()}, mode=0o600)


def _render_mssql(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """SQL Server: the `sa` password and the nexus-mssql login's.

    SQL Server refuses a password without three of the four character
    classes and does not start with one, so that is checked here too,
    where the message can name the cause.
    """
    secrets = {"MSSQL_SA_PASSWORD": c.mssql_sa_password, "MSSQL_PASSWORD": c.mssql_password}
    _require("SQL Server", secrets, "starting SQL Server without a password")
    weak = sorted(
        k
        for k, v in secrets.items()
        if not (
            any(ch.isupper() for ch in v or "")
            and any(ch.islower() for ch in v or "")
            and any(ch.isdigit() for ch in v or "")
        )
    )
    if weak:
        raise ServiceEnvError(
            f"SQL Server enabled but {', '.join(weak)} lacks an upper-case letter, a "
            "lower-case letter or a digit, which SQL Server's password policy needs. "
            "They come from random_password with min_upper, min_lower and min_numeric.",
        )
    return RenderedEnv(env_vars={k: v or "" for k, v in secrets.items()}, mode=0o600)


def _render_conduit(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Conduit: the API token. Conduit refuses to bind beyond localhost
    without one, so an empty token would stop the stack."""
    _require(
        "Conduit", {"CONDUIT_API_TOKEN": c.conduit_api_token}, "starting Conduit without a token"
    )
    return RenderedEnv(env_vars={"CONDUIT_API_TOKEN": c.conduit_api_token or ""}, mode=0o600)


def _single_secret_renderer(
    stack: str, key: str, field: str, why: str
) -> Callable[[NexusConfig, BootstrapEnv], RenderedEnv]:
    """A renderer for a stack whose .env is exactly one generated secret."""

    def render(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
        value = getattr(c, field)
        _require(stack, {key: value}, why)
        return RenderedEnv(env_vars={key: value or ""}, mode=0o600)

    render.__name__ = f"_render_{field}"
    return render


_render_rabbitmq = _single_secret_renderer(
    "RabbitMQ", "RABBITMQ_PASSWORD", "rabbitmq_password", "starting RabbitMQ without a password"
)
_render_mosquitto = _single_secret_renderer(
    "Mosquitto", "MOSQUITTO_PASSWORD", "mosquitto_password", "starting Mosquitto without a password"
)
_render_rstudio = _single_secret_renderer(
    "RStudio",
    "RSTUDIO_PASSWORD",
    "rstudio_password",
    "letting Rocker print a generated password to the log",
)


_render_nats = _single_secret_renderer(
    "NATS", "NATS_PASSWORD", "nats_password", "starting NATS without a password"
)
_render_jena_fuseki = _single_secret_renderer(
    "Jena Fuseki",
    "FUSEKI_ADMIN_PASSWORD",
    "jena_fuseki_admin_password",
    "writing a shiro.ini without a password",
)


def _render_zeppelin(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Zeppelin: the admin password and the one browser origin it accepts.

    Zeppelin 0.12 allows no cross-origin REST or WebSocket request by
    default (``zeppelin.server.allowed.origins`` is empty in the compiled
    defaults; the ``*`` in the shipped template is only a template).
    Behind the tunnel the browser sends ``Origin: https://zeppelin.<domain>``,
    which is neither the container's hostname nor ``localhost``, so the
    login POST was refused by its CorsFilter. ZEPPELIN_ALLOWED_ORIGINS
    names exactly that origin rather than ``*``.
    """
    _require(
        "Zeppelin",
        {"ZEPPELIN_ADMIN_PASSWORD": c.zeppelin_admin_password},
        "writing a shiro.ini without a password",
    )
    host = service_host("zeppelin", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            "ZEPPELIN_ADMIN_PASSWORD": c.zeppelin_admin_password or "",
            "ZEPPELIN_ALLOWED_ORIGINS": f"https://{host}",
        },
        mode=0o600,
    )


_render_surrealdb = _single_secret_renderer(
    "SurrealDB",
    "SURREALDB_PASSWORD",
    "surrealdb_password",
    "starting SurrealDB without a root user",
)


def _render_searxng(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """SearXNG: the key it signs cookies and image-proxy URLs with. The
    image refuses to start with its placeholder key."""
    _require(
        "SearXNG",
        {"SEARXNG_SECRET": c.searxng_secret},
        "starting SearXNG without a secret key",
    )
    return RenderedEnv(env_vars={"SEARXNG_SECRET": c.searxng_secret or ""}, mode=0o600)


def _render_bookstack(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """BookStack: app key, database passwords and the admin login.

    nexus-admin.sh turns the image's default admin@admin.com / password
    into the stack user's account; without these values it would halt the
    container, so failing here names the cause first. APP_URL must be the
    public URL, or every link and redirect points at localhost.
    """
    secrets = {
        "BOOKSTACK_APP_KEY": c.bookstack_app_key,
        "BOOKSTACK_DB_PASSWORD": c.bookstack_db_password,
        "BOOKSTACK_DB_ROOT_PASSWORD": c.bookstack_db_root_password,
        "BOOKSTACK_ADMIN_PASSWORD": c.bookstack_admin_password,
    }
    _require("BookStack", secrets, "replacing the default admin with an empty login")
    if len(c.bookstack_app_key or "") != 32:
        raise ServiceEnvError(
            "BookStack: BOOKSTACK_APP_KEY is not 32 characters; Laravel's "
            "AES-256-CBC cipher needs exactly 32 bytes."
        )
    host = service_host("bookstack", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            **{k: v or "" for k, v in secrets.items()},
            "BOOKSTACK_ADMIN_EMAIL": _admin_email("BookStack", e),
            "BOOKSTACK_APP_URL": f"https://{host}",
        },
        mode=0o600,
    )


def _multi_secret_renderer(
    stack: str, keys: dict[str, str], why: str
) -> Callable[[NexusConfig, BootstrapEnv], RenderedEnv]:
    """A renderer for a stack whose .env is a fixed set of generated
    secrets, mapping each env name to its NexusConfig field."""

    def render(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
        values = {key: getattr(c, field) for key, field in keys.items()}
        _require(stack, values, why)
        return RenderedEnv(env_vars={k: v or "" for k, v in values.items()}, mode=0o600)

    render.__name__ = f"_render_{next(iter(keys.values()))}"
    return render


_render_dragonfly = _single_secret_renderer(
    "DragonflyDB",
    "DRAGONFLY_PASSWORD",
    "dragonfly_password",
    "writing an ACL file with an empty password",
)
_render_oracle = _multi_secret_renderer(
    "Oracle Database Free",
    {"ORACLE_PASSWORD": "oracle_password", "ORACLE_SYSTEM_PASSWORD": "oracle_system_password"},
    "creating the database with an empty password",
)
_render_arcadedb = _multi_secret_renderer(
    "ArcadeDB",
    {"ARCADEDB_PASSWORD": "arcadedb_password", "ARCADEDB_ROOT_PASSWORD": "arcadedb_root_password"},
    "leaving the server waiting for a root password on its console",
)
_render_milvus = _multi_secret_renderer(
    "Milvus",
    {"MILVUS_PASSWORD": "milvus_password", "MILVUS_ROOT_PASSWORD": "milvus_root_password"},
    "seeding root with an empty password",
)
_render_fluss = _single_secret_renderer(
    "Apache Fluss",
    "FLUSS_PASSWORD",
    "fluss_password",
    "declaring a SASL user with an empty password",
)
_render_pinot = _single_secret_renderer(
    "Apache Pinot",
    "PINOT_PASSWORD",
    "pinot_password",
    "declaring a login with an empty password",
)
_render_druid = _multi_secret_renderer(
    "Apache Druid",
    {
        "DRUID_ADMIN_PASSWORD": "druid_admin_password",
        "DRUID_SYSTEM_PASSWORD": "druid_system_password",
        "DRUID_DB_PASSWORD": "druid_db_password",
    },
    "starting Druid with an empty password",
)
_render_datahub = _multi_secret_renderer(
    "DataHub",
    {
        "DATAHUB_ADMIN_PASSWORD": "datahub_admin_password",
        "DATAHUB_DB_PASSWORD": "datahub_db_password",
        "DATAHUB_SECRET": "datahub_secret",
        "DATAHUB_SYSTEM_CLIENT_SECRET": "datahub_system_client_secret",
        "DATAHUB_TOKEN_SERVICE_SIGNING_KEY": "datahub_token_signing_key",
        "DATAHUB_TOKEN_SERVICE_SALT": "datahub_token_salt",
        "DATAHUB_ENCRYPTION_KEY": "datahub_encryption_key",
    },
    "starting DataHub with its public default keys",
)


def _render_baserow(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Baserow: the admin baserow-init claims, and the public URL Baserow
    builds links from and checks the Host header against."""
    _require(
        "Baserow",
        {"BASEROW_ADMIN_PASSWORD": c.baserow_admin_password},
        "leaving the first sign-up open to claim the admin account",
    )
    host = service_host("baserow", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            "BASEROW_ADMIN_PASSWORD": c.baserow_admin_password or "",
            "BASEROW_ADMIN_EMAIL": _admin_email("Baserow", e),
            "BASEROW_URL": f"https://{host}",
            "BASEROW_HOST": host,
        },
        mode=0o600,
    )


def _render_directus(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Directus: the token secret, the admin it creates at bootstrap and its
    database. Without both admin values Directus leaves its setup page open
    to the first visitor."""
    secrets = {
        "DIRECTUS_SECRET": c.directus_secret,
        "DIRECTUS_ADMIN_PASSWORD": c.directus_admin_password,
        "DIRECTUS_DB_PASSWORD": c.directus_db_password,
    }
    _require("Directus", secrets, "leaving the setup page open to claim the admin account")
    host = service_host("directus", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            **{k: v or "" for k, v in secrets.items()},
            "DIRECTUS_ADMIN_EMAIL": _admin_email("Directus", e),
            "DIRECTUS_URL": f"https://{host}",
        },
        mode=0o600,
    )


def _render_grist(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Grist: the session secret, its public URL, and the admin, which must
    be the email Cloudflare Access passes in for the stack user."""
    _require(
        "Grist",
        {"GRIST_SESSION_SECRET": c.grist_session_secret},
        "signing sessions with an empty secret",
    )
    host = service_host("grist", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            "GRIST_SESSION_SECRET": c.grist_session_secret or "",
            "GRIST_ADMIN_EMAIL": _admin_email("Grist", e),
            "GRIST_URL": f"https://{host}",
        },
        mode=0o600,
    )


def _render_phoenix(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Arize Phoenix: the token secret, the initial admin password and the
    public URL used for links, secure cookies and the CSRF origin check."""
    secrets = {
        "PHOENIX_SECRET": c.phoenix_secret,
        "PHOENIX_ADMIN_PASSWORD": c.phoenix_admin_password,
    }
    _require("Arize Phoenix", secrets, "starting with authentication on and no secret")
    secret = c.phoenix_secret or ""
    if (
        len(secret) < 32
        or not any(ch.isdigit() for ch in secret)
        or not any(ch.islower() for ch in secret)
    ):
        raise ServiceEnvError(
            "Arize Phoenix: PHOENIX_SECRET must be at least 32 characters with a "
            "digit and a lowercase letter, or Phoenix refuses to start."
        )
    host = service_host("phoenix", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={**{k: v or "" for k, v in secrets.items()}, "PHOENIX_URL": f"https://{host}"},
        mode=0o600,
    )


def _render_zenml(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """ZenML: the admin it activates itself with, its JWT signing key, the
    key for its secrets store, and the public URL."""
    secrets = {
        "ZENML_ADMIN_PASSWORD": c.zenml_admin_password,
        "ZENML_JWT_SECRET": c.zenml_jwt_secret,
        "ZENML_ENCRYPTION_KEY": c.zenml_encryption_key,
    }
    _require("ZenML", secrets, "activating the server with an empty admin password")
    host = service_host("zenml", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={**{k: v or "" for k, v in secrets.items()}, "ZENML_URL": f"https://{host}"},
        mode=0o600,
    )


def _require_b64_32(stack: str, key: str, value: str | None) -> str:
    """A key that the application base64-decodes and needs as exactly 32
    bytes, from a tofu random_id's b64_std. The message names the key,
    never its value."""
    try:
        decoded = base64.b64decode(value or "", validate=True)
    except ValueError:
        decoded = b""
    if len(decoded) != 32:
        raise ServiceEnvError(
            f"{stack} enabled but {key} is not the base64 of 32 bytes -- it comes "
            "from a random_id with byte_length = 32 (b64_std)."
        )
    return value or ""


def _render_testgen(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """DataOps TestGen: nexus-admin's password, the keys that encrypt the
    target-database credentials it stores, its JWT key and its database."""
    secrets = {
        "TESTGEN_PASSWORD": c.testgen_password,
        "TESTGEN_DECRYPT_SALT": c.testgen_decrypt_salt,
        "TESTGEN_DECRYPT_PASSWORD": c.testgen_decrypt_password,
        "TESTGEN_DB_PASSWORD": c.testgen_db_password,
    }
    _require("DataOps TestGen", secrets, "creating nexus-admin with an empty password")
    jwt_key = _require_b64_32("DataOps TestGen", "TESTGEN_JWT_KEY", c.testgen_jwt_key)
    host = service_host("testgen", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            **{k: v or "" for k, v in secrets.items()},
            "TESTGEN_JWT_KEY": jwt_key,
            "TESTGEN_URL": f"https://{host}",
        },
        mode=0o600,
    )


def _render_entropy_data(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Entropy Data: its database, the public URL used in its links, and
    the stack user's email as super-admin. Accounts are created by their
    users, who accept Entropy Data's terms when they sign up."""
    _require(
        "Entropy Data",
        {"ENTROPY_DATA_DB_PASSWORD": c.entropy_data_db_password},
        "creating its database with an empty password",
    )
    host = service_host("entropy-data", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            "ENTROPY_DATA_DB_PASSWORD": c.entropy_data_db_password or "",
            "ENTROPY_DATA_ADMIN_EMAIL": _admin_email("Entropy Data", e),
            "ENTROPY_DATA_URL": f"https://{host}",
        },
        mode=0o600,
    )


def _render_marmot(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Marmot: the admin password marmot-init sets in place of `admin`, its
    database, and the 32-byte key for stored source credentials."""
    secrets = {
        "MARMOT_ADMIN_PASSWORD": c.marmot_admin_password,
        "MARMOT_DB_PASSWORD": c.marmot_db_password,
    }
    _require("Marmot", secrets, "leaving the default admin/admin login in place")
    key = _require_b64_32("Marmot", "MARMOT_ENCRYPTION_KEY", c.marmot_encryption_key)
    host = service_host("marmot", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            **{k: v or "" for k, v in secrets.items()},
            "MARMOT_ENCRYPTION_KEY": key,
            "MARMOT_URL": f"https://{host}",
        },
        mode=0o600,
    )


_render_evidently = _single_secret_renderer(
    "Evidently",
    "EVIDENTLY_SECRET",
    "evidently_secret",
    "letting any container on app-network write and delete projects",
)
_render_odd_platform = _multi_secret_renderer(
    "ODD Platform",
    {
        "ODD_PLATFORM_PASSWORD": "odd_platform_password",
        "ODD_PLATFORM_DB_PASSWORD": "odd_platform_db_password",
    },
    "logging in with an empty password",
)


_HEX_32_BYTES = re.compile(r"[0-9a-f]{64}")


def _render_openbao(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """OpenBao: the static seal key and nexus-admin's password.

    The seal key must be 32 bytes, as 64 hex characters (tofu's
    random_id.hex). Anything else and the server cannot unseal, which shows
    only as a container stuck at 503; checking here names the cause.
    """
    secrets = {
        "OPENBAO_UNSEAL_KEY": c.openbao_unseal_key,
        "OPENBAO_ADMIN_PASSWORD": c.openbao_admin_password,
    }
    _require("OpenBao", secrets, "starting OpenBao without a seal key or an admin login")
    if not _HEX_32_BYTES.fullmatch(c.openbao_unseal_key or ""):
        raise ServiceEnvError(
            "OpenBao: OPENBAO_UNSEAL_KEY is not 64 hex characters (32 bytes); "
            "the static seal could not use it."
        )
    return RenderedEnv(env_vars={k: v or "" for k, v in secrets.items()}, mode=0o600)


def _render_node_red(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Node-RED: the editor login and the key that encrypts credentials in
    flows. settings.js refuses to start without the login, because the
    editor runs arbitrary code."""
    secrets = {
        "NODE_RED_ADMIN_PASSWORD": c.node_red_admin_password,
        "NODE_RED_CREDENTIAL_SECRET": c.node_red_credential_secret,
    }
    _require("Node-RED", secrets, "starting the editor without a login")
    return RenderedEnv(env_vars={k: v or "" for k, v in secrets.items()}, mode=0o600)


def _render_mysql(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """MySQL: root and nexus-mysql passwords. The image refuses to
    initialise without a root password; failing here names the cause."""
    secrets = {"MYSQL_ROOT_PASSWORD": c.mysql_root_password, "MYSQL_PASSWORD": c.mysql_password}
    _require("MySQL", secrets, "initialising MySQL without passwords")
    return RenderedEnv(env_vars={k: v or "" for k, v in secrets.items()}, mode=0o600)


def _render_starrocks(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """StarRocks: the password start.sh gives root and nexus-starrocks.

    Without it root would keep the image's empty password, open to every
    container on app-network. start.sh quotes it inside SQL, so only an
    alphanumeric value -- what random_password.starrocks_root generates --
    is let through; anything else could break or change the statement.
    """
    if _empty(c.starrocks_root_password):
        raise ServiceEnvError(
            "StarRocks enabled but STARROCKS_ROOT_PASS is empty -- it comes from "
            "the tofu output `starrocks_root_password` "
            "(random_password.starrocks_root). Aborting rather than starting "
            "StarRocks with a passwordless root.",
        )
    if (
        not (c.starrocks_root_password or "").isascii()
        or not (c.starrocks_root_password or "").isalnum()
    ):
        # Deliberately says nothing about the value: this lands in a public log.
        raise ServiceEnvError(
            "StarRocks enabled but STARROCKS_ROOT_PASS is not alphanumeric. "
            "stacks/starrocks/start.sh embeds it in SQL; it should come from "
            "random_password.starrocks_root, which has special = false.",
        )
    return RenderedEnv(
        env_vars={"STARROCKS_ROOT_PASSWORD": c.starrocks_root_password or ""}, mode=0o600
    )


def _render_questdb(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """QuestDB: time-series database. One secret — the PostgreSQL-wire
    password, replacing QuestDB's documented default of ``quest`` for the
    equally documented user ``admin``. The compose file also overrides the
    username to ``nexus-questdb``.

    The port is not published, but it is reachable at ``questdb:8812``
    from every other stack on app-network, which is why the default is
    replaced rather than tolerated.

    Fail-fast guard: an empty value would leave QuestDB accepting the
    empty string as its password, which is worse than the default it
    replaces because nothing about it looks wrong in a config dump.
    """
    if _empty(c.questdb_pg_password):
        raise ServiceEnvError(
            "QuestDB enabled but QUESTDB_PG_PASSWORD is empty — "
            "`tofu apply` in tofu/stack generates random_password.questdb_pg "
            "and the same run pushes it to Infisical; an empty value here "
            "means one of those did not complete, so check both steps in "
            "this run's log. Aborting rather than starting the "
            "PostgreSQL-wire listener with an empty password.",
        )
    return RenderedEnv(
        env_vars={
            "QUESTDB_PG_PASSWORD": c.questdb_pg_password or "",
        },
    )


def _render_opensearch(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """OpenSearch: standalone search engine + Dashboards. One secret, used
    twice — the node takes it as OPENSEARCH_INITIAL_ADMIN_PASSWORD and
    Dashboards uses it to authenticate against the node.

    Distinct from Marquez's own OpenSearch, which lives inside that stack
    with its own credential. The two never share, so disabling one leaves
    the other working.

    Fail-fast guard: OpenSearch refuses to start without the password and
    Dashboards then waits on a container that never becomes healthy, with
    the real cause two logs away.
    """
    if _empty(c.opensearch_admin_password):
        raise ServiceEnvError(
            "OpenSearch enabled but OPENSEARCH_ADMIN_PASSWORD is empty — "
            "`tofu apply` in tofu/stack generates "
            "random_password.opensearch_admin and the same run pushes it to "
            "Infisical; an empty value here means one of those did not "
            "complete, so check both steps in this run's log. Aborting: the "
            "node refuses to start without "
            "OPENSEARCH_INITIAL_ADMIN_PASSWORD.",
        )
    return RenderedEnv(
        env_vars={
            "OPENSEARCH_ADMIN_PASSWORD": c.opensearch_admin_password or "",
        },
    )


def _render_marquez(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Marquez: OpenLineage backend. Two secrets — the lineage database
    password and the OpenSearch admin password backing fuzzy search.
    Neither is a *Marquez* credential: Marquez ships no user management at
    all, so there is nothing to log into. Each secret authenticates one
    backing service (the OpenSearch one is that node's admin account).

    Cloudflare Access gates the published browser route and nothing else.
    The API sits on app-network with no published port, so any other
    container reaches it without credentials or an Access session — the
    boundary is the Docker network, not Access. Same model and same caveat
    as Lakekeeper.

    Fail-fast guard for the same reason as Lakekeeper and HedgeDoc: an
    empty password leaves the Postgres init with no auth and the API
    restart-looping behind a cryptic log line. Better to abort at deploy
    time pointing at the missing Tofu apply.

    No *_DOMAIN variable: unlike Lakekeeper, Marquez generates no
    absolute URLs that clients follow, and the web container reaches the
    API over the Docker network rather than through the public host.
    """
    if _empty(c.marquez_db_password):
        raise ServiceEnvError(
            "Marquez enabled but MARQUEZ_DB_PASSWORD is empty — "
            "`tofu apply` in tofu/stack generates "
            "random_password.marquez_db_password and the same run pushes it "
            "to Infisical; an empty value here means one of those did not "
            "complete, so check both steps in this run's log. Aborting to "
            "avoid a restart-looping Postgres container with no auth.",
        )
    if _empty(c.marquez_opensearch_password):
        raise ServiceEnvError(
            "Marquez enabled but MARQUEZ_OPENSEARCH_PASSWORD is empty — "
            "`tofu apply` in tofu/stack generates "
            "random_password.marquez_opensearch_admin and the same run "
            "pushes it to Infisical; an empty value here means one of those "
            "did not complete, so check both steps in this run's log. "
            "OpenSearch refuses to start without "
            "OPENSEARCH_INITIAL_ADMIN_PASSWORD and Marquez then waits on a "
            "container that never becomes healthy.",
        )
    return RenderedEnv(
        env_vars={
            "MARQUEZ_DB_PASSWORD": c.marquez_db_password or "",
            "MARQUEZ_OPENSEARCH_PASSWORD": c.marquez_opensearch_password or "",
        },
    )


def _render_evidence(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Evidence: SQL+markdown BI runtime. The bundled sample project
    queries ``evidence-db``, the Postgres container this stack owns, so
    we pipe through the dedicated ``evidence_db_password`` field plus the
    absolute public URL Evidence uses for OG tags + canonical links.

    It used to pipe through ``postgres_password``, pointing the bundled
    source at the shared ``postgres`` stack. That stack is not ``core``,
    so it is off unless the operator enables it, and Evidence's
    entrypoint runs ``npm run sources`` before the dev server and treats
    an unreachable source as fatal — enabling Evidence alone produced
    ``getaddrinfo EAI_AGAIN postgres`` and a restart loop.

    Not "via env-var interpolation", which this docstring said until
    #725: Evidence reads ``sources/*/connection.yaml`` literally and
    does not expand ``${VAR}`` in it. The compose turns this value into
    ``EVIDENCE_SOURCE__evidence_db__password``, which Evidence merges
    over that file — the documented override, and the only part of the
    connection that travels through the environment.

    No fail-fast guard, but the reasoning has narrowed. An empty password
    no longer means "the operator wired an external warehouse instead":
    the database is part of the stack, so an empty value here means the
    tofu output was missing, and the symptom is an auth failure at
    ``npm run sources`` rather than a working page with one broken query.
    Raising here would swap a legible container log for a pipeline abort
    that names no service, so the guard still belongs downstream.
    """
    domain_host = service_host("evidence", e.domain or "", e.subdomain_separator)
    return RenderedEnv(
        env_vars={
            "EVIDENCE_DB_PASSWORD": c.evidence_db_password or "",
            "EVIDENCE_BASE_URL": f"https://{domain_host}",
        },
    )


def _render_litellm(
    c: NexusConfig, e: BootstrapEnv, *, litellm_config_template: str | None = None
) -> RenderedEnv:
    """LiteLLM Proxy: env vars + a generated ``config.yaml`` sidecar
    that maps OpenAI-compatible model names to backend providers.

    The shipped ``config.yaml.template`` (in ``stacks/litellm/``) is the
    operator-editable source of truth — committed to git, survives
    spin-up cycles. The renderer copies it verbatim to the generated
    ``config.yaml`` (gitignored, bind-mounted into the container).
    Alternative operator workflow: add models via the /ui at runtime;
    STORE_MODEL_IN_DB persists those in Postgres across restarts.

    Template is normally injected by ``render_all_env_files`` (parallel
    to Grafana's ``prometheus_template`` dispatch) so it works with
    the repo checkout, with installed wheels, and with custom
    stacks_dir fixtures. The ``_load_litellm_config_template()``
    fallback is kept for direct test callers that bypass orchestration.

    Fail-fast guard: master key + salt key + DB password must all be
    set. Without master_key LiteLLM rejects all requests; without
    salt_key the DB-stored derived keys can't be verified; without
    db_password the Postgres init crashes.
    """
    if _empty(c.litellm_master_key) or _empty(c.litellm_salt_key) or _empty(c.litellm_db_password):
        missing = [
            name
            for name, value in (
                ("LITELLM_MASTER_KEY", c.litellm_master_key),
                ("LITELLM_SALT_KEY", c.litellm_salt_key),
                ("LITELLM_DB_PASSWORD", c.litellm_db_password),
            )
            if _empty(value)
        ]
        raise ServiceEnvError(
            f"LiteLLM enabled but {', '.join(missing)} empty — run "
            "`tofu apply` (initial-setup workflow) to generate the "
            "random_password.litellm_master_key + random_password.litellm_salt_key + "
            "random_password.litellm_db_password resources + push to "
            "Infisical, then re-run spin-up. Aborting to avoid an "
            "auth-bypass / DB-auth-failure container.",
        )
    config_yaml = (
        litellm_config_template
        if litellm_config_template is not None
        else _load_litellm_config_template()
    )
    return RenderedEnv(
        env_vars={
            "LITELLM_MASTER_KEY": c.litellm_master_key or "",
            "LITELLM_SALT_KEY": c.litellm_salt_key or "",
            "LITELLM_DB_PASSWORD": c.litellm_db_password or "",
            "LITELLM_UI_USERNAME": c.admin_username or DEFAULT_ADMIN_USERNAME,
        },
        sidecars=(
            # mode 0o644: bind-mounted into the litellm container which
            # runs as non-root; the api_keys in this file (if any) are
            # protected by the host-access barrier (SSH behind CF Tunnel
            # + email OTP) just like .env files for other services.
            SidecarFile(relative_path="config.yaml", content=config_yaml, mode=0o644),
        ),
    )


def _load_litellm_config_template() -> str:
    """Load ``stacks/litellm/config.yaml.template`` from the repo.

    Resolved relative to this Python file. Tests can monkey-patch
    this function to inject a fixture template (same pattern as
    :func:`_load_prometheus_template`).
    """
    project_root = Path(__file__).resolve().parents[2]
    template_path = project_root / "stacks" / "litellm" / "config.yaml.template"
    return template_path.read_text(encoding="utf-8")


def _render_mage(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    return RenderedEnv(env_vars={"MAGE_ADMIN_PASSWORD": c.mage_admin_password or ""})


def _render_sftpgo(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Fail-fast: empty admin OR user password aborts the deploy.

    Raises :class:`ServiceEnvError` so the CLI maps to rc=2. Mode
    0o600 because the file holds the admin credential in cleartext.
    """
    if _empty(c.sftpgo_admin_password) or _empty(c.sftpgo_user_password):
        raise ServiceEnvError(
            "SFTPGo: SFTPGO_ADMIN_PASSWORD and SFTPGO_USER_PASSWORD "
            "must both be set in SECRETS_JSON. Run `tofu apply` to "
            "regenerate the random_password resources.",
        )
    return RenderedEnv(
        env_vars={"SFTPGO_ADMIN_PASSWORD": c.sftpgo_admin_password or ""},
        mode=0o600,
    )


def _render_redpanda_console(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """The env var is REDPANDA_ADMIN_PASS (not _PASSWORD) — kept
    that way so external tooling/docs that read
    stacks/redpanda-console/.env see the same key."""
    return RenderedEnv(env_vars={"REDPANDA_ADMIN_PASS": c.redpanda_admin_password or ""})


def _render_hoppscotch(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    domain = e.domain or ""
    db_pass = c.hoppscotch_db_password or ""
    host = service_host("hoppscotch", domain, e.subdomain_separator)
    base = f"https://{host}"
    return RenderedEnv(
        env_vars={
            "DATABASE_URL": (
                f"postgres://nexus-hoppscotch:{db_pass}@hoppscotch-db:5432/hoppscotch"
            ),
            "POSTGRES_PASSWORD": db_pass,
            "JWT_SECRET": c.hoppscotch_jwt_secret or "",
            "SESSION_SECRET": c.hoppscotch_session_secret or "",
            "DATA_ENCRYPTION_KEY": c.hoppscotch_encryption_key or "",
            "REDIRECT_URL": base,
            "WHITELISTED_ORIGINS": base,
            "VITE_BASE_URL": base,
            "VITE_SHORTCODE_BASE_URL": base,
            "VITE_ADMIN_URL": f"{base}/admin",
            "VITE_BACKEND_GQL_URL": f"{base}/backend/graphql",
            "VITE_BACKEND_WS_URL": f"wss://{host}/backend/graphql",
            "VITE_BACKEND_API_URL": f"{base}/backend/v1",
            "VITE_ALLOWED_AUTH_PROVIDERS": "EMAIL",
            "MAILER_USE_CUSTOM_CONFIGS": "true",
            "MAILER_SMTP_ENABLE": "false",
            "TOKEN_SALT_COMPLEXITY": "10",
            "MAGIC_LINK_TOKEN_VALIDITY": "3",
            "REFRESH_TOKEN_VALIDITY": "604800000",
            "ACCESS_TOKEN_VALIDITY": "86400000",
            "ENABLE_SUBPATH_BASED_ACCESS": "false",
        },
    )


def _render_meltano(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    return RenderedEnv(env_vars={"MELTANO_DB_PASSWORD": c.meltano_db_password or ""})


def _render_soda(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    return RenderedEnv(env_vars={"SODA_DB_PASSWORD": c.soda_db_password or ""})


def _render_postgres(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    return RenderedEnv(env_vars={"POSTGRES_PASSWORD": c.postgres_password or ""})


def _render_pg_ducklake(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Two-path bootstrap SQL emission.

    - **S3 path** (all 5 Hetzner vars present incl. region): emit
      ``duckdb.drop_secret('ducklake_s3')`` (idempotent, wrapped in
      DO/EXCEPTION) + ``duckdb.create_simple_secret(...)`` + ``ALTER
      SYSTEM SET ducklake.default_table_path = 's3://<bucket>/';``
      + ``SELECT pg_reload_conf();``.
    - **Local fallback** (any S3 var missing): emit ``ALTER SYSTEM
      SET ducklake.default_table_path = '/var/lib/ducklake/';
      SELECT pg_reload_conf();`` only — no drop_secret on the
      fallback path.

    The SQL goes into ``stacks/pg-ducklake/init/00-ducklake-bootstrap.sql``
    as a sidecar. pg-ducklake's container runs ``init/`` SQL files
    on first start; the per-spin-up re-apply for credential rotation
    is handled by the pg-ducklake admin-setup hook in
    :mod:`nexus_deploy.services`.
    """
    has_s3 = (
        bool(c.hetzner_s3_server)
        and bool(c.hetzner_s3_access_key)
        and bool(c.hetzner_s3_secret_key)
        and bool(c.hetzner_s3_bucket_pgducklake)
    )
    has_s3 = has_s3 and bool(c.hetzner_s3_region)
    if has_s3:
        bucket_sql = _escape_sql(c.hetzner_s3_bucket_pgducklake or "")
        sql = f"""-- Auto-generated by nexus_deploy.service_env.
-- Re-applied via 'docker exec ... psql -f' after every spin-up
-- to handle credential rotation.

-- Drop existing secret if present (idempotent for credential rotation)
DO $$ BEGIN
    PERFORM duckdb.drop_secret('ducklake_s3');
EXCEPTION WHEN OTHERS THEN NULL;
END $$;

-- Create S3 secret for DuckLake Parquet storage
SELECT duckdb.create_simple_secret(
    type := 'S3',
    name := 'ducklake_s3',
    key_id := '{_escape_sql(c.hetzner_s3_access_key or "")}',
    secret := '{_escape_sql(c.hetzner_s3_secret_key or "")}',
    region := '{_escape_sql(c.hetzner_s3_region or "")}',
    endpoint := '{_escape_sql(c.hetzner_s3_server or "")}',
    url_style := 'path',
    scope := 's3://{bucket_sql}/'
);

-- Set default storage path for new DuckLake tables
ALTER SYSTEM SET ducklake.default_table_path = 's3://{bucket_sql}/';
SELECT pg_reload_conf();
"""
    else:
        sql = """-- Auto-generated by nexus_deploy.service_env.
-- No Hetzner Object Storage configured - using local volume fallback
ALTER SYSTEM SET ducklake.default_table_path = '/var/lib/ducklake/';
SELECT pg_reload_conf();
"""
    return RenderedEnv(
        env_vars={"PG_DUCKLAKE_PASSWORD": c.pgducklake_password or ""},
        sidecars=(SidecarFile(relative_path="init/00-ducklake-bootstrap.sql", content=sql),),
    )


def _render_timescaledb(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """TimescaleDB: one secret, the ``nexus-timescaledb`` superuser password.

    Fail-fast on an empty value. The compose file reads it as
    ``${TIMESCALEDB_PASSWORD:?...}``, so an empty value would stop the
    container rather than start it wrong -- but failing here names the
    cause, while failing there produces a compose error the operator has
    to trace back. Without either guard, initdb would create a superuser
    with an empty password on a database every stack on app-network can
    reach.

    The password only takes effect on first init. Once the volume holds a
    cluster, the image's entrypoint skips initdb and ignores
    ``POSTGRES_PASSWORD``, exactly as for the shared ``postgres`` stack.
    """
    if _empty(c.timescaledb_password):
        raise ServiceEnvError(
            "TimescaleDB enabled but TIMESCALEDB_PASSWORD is empty -- "
            "it comes from the tofu output `timescaledb_password`."
        )
    return RenderedEnv(
        env_vars={"TIMESCALEDB_PASSWORD": c.timescaledb_password or ""},
        # 0o600: the file holds a superuser password in cleartext, the same
        # reason _render_influxdb restricts its own.
        mode=0o600,
    )


def _render_pgadmin(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """pgAdmin .env + a sidecar ``pgpass`` file consumed by the
    pre-configured Nexus PostgreSQL server (servers.json references
    ``PassFile: /pgpass``).

    Format is the standard libpq pgpass: ``host:port:db:user:password``.
    Written 0o644 (not 0o600) because the file is owned by the
    deploy-runner user but read inside the container by the
    ``pgadmin`` user (uid 5050) — libpq's 0o600 check doesn't
    apply because pgAdmin uses the PassFile via its own loader,
    not libpq. The file lives at /opt/docker-server/stacks/pgadmin/
    on the host, only reachable via SSH (CF Tunnel + key auth).
    """
    pgpass_content = f"postgres:5432:postgres:nexus-postgres:{c.postgres_password or ''}\n"
    return RenderedEnv(
        env_vars={
            "ADMIN_EMAIL": e.admin_email or "",
            "PGADMIN_PASSWORD": c.pgadmin_password or "",
        },
        sidecars=(SidecarFile(relative_path="pgpass", content=pgpass_content, mode=0o644),),
    )


def _render_prefect(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Prefect: DB + UI vars + R2 credentials.

    R2_* are exposed in stacks/prefect/.env (the same pattern Jupyter
    uses for HETZNER_S3_*) so seeded flows can read them via
    ``os.environ["R2_ENDPOINT"]`` etc. without a separate Infisical
    secret-sync setup. Empty values are kept as empty strings — the
    flow can detect that and raise a clear 'configure R2 first'
    error instead of crashing with KeyError at runtime.
    """
    return RenderedEnv(
        env_vars={
            "PREFECT_DB_PASSWORD": c.prefect_db_password or "",
            "PREFECT_UI_API_URL": f"https://{service_host('prefect', e.domain or '', e.subdomain_separator)}/api",
            "R2_ENDPOINT": c.r2_data_endpoint or "",
            "R2_ACCESS_KEY": c.r2_data_access_key or "",
            "R2_SECRET_KEY": c.r2_data_secret_key or "",
            "R2_BUCKET": c.r2_data_bucket or "",
        },
    )


def _render_windmill(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    return RenderedEnv(
        env_vars={
            "WINDMILL_DB_PASSWORD": c.windmill_db_password or "",
            "WINDMILL_SUPERADMIN_SECRET": c.windmill_superadmin_secret or "",
            "DOMAIN": e.domain or "",
        },
    )


def _render_superset(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    return RenderedEnv(
        env_vars={
            "SUPERSET_ADMIN_PASSWORD": c.superset_admin_password or "",
            "SUPERSET_DB_PASSWORD": c.superset_db_password or "",
            "SUPERSET_SECRET_KEY": c.superset_secret_key or "",
            "ADMIN_EMAIL": e.admin_email or "",
            "DOMAIN": e.domain or "",
        },
    )


def _render_openmetadata(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """OpenMetadata admin password is NOT written to .env. It's
    pushed to Infisical (key ``OPENMETADATA_PASSWORD``) and applied
    to the running stack via REST in :func:`services.run_admin_setups`.
    Writing it here would only widen the on-disk secret-exposure
    surface."""
    return RenderedEnv(
        env_vars={
            "OPENMETADATA_DB_PASSWORD": c.openmetadata_db_password or "",
            "OPENMETADATA_AIRFLOW_PASSWORD": c.openmetadata_airflow_password or "",
            "OPENMETADATA_FERNET_KEY": c.openmetadata_fernet_key or "",
            "OPENMETADATA_PRINCIPAL_DOMAIN": e.om_principal_domain or "",
        },
    )


def _render_gitea(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    return RenderedEnv(
        env_vars={
            "GITEA_DB_PASSWORD": c.gitea_db_password or "",
            "DOMAIN": e.domain or "",
        },
    )


def _render_forgejo(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """The forge itself. Guard: FORGEJO_DB_PASS.

    Deliberately does NOT carry the runner's registration secret. That
    belongs to the separate ``forgejo-runner`` stack, and a credential
    the forge never uses has no business in the environment of the one
    process here that is exposed through the tunnel.
    """
    if _empty(c.forgejo_db_password):
        return RenderedEnv(skip_reason="FORGEJO_DB_PASS required")
    return RenderedEnv(
        env_vars={
            "FORGEJO_DB_PASSWORD": c.forgejo_db_password or "",
            # The public hostname, composed with the subdomain separator
            # like KESTRA_URL and the SSH host (#947). ROOT_URL drives the
            # clone URLs and every OAuth redirect, so it has to name the
            # host that is actually routed.
            #
            # Until #947 this was a plain dot, reasoning that main.tf
            # builds every DNS record as `${subdomain}.${var.domain}`
            # whatever the separator. True for the template on its own,
            # but the only setup that sets the separator to "-" is a
            # Nexus-Conductor fork, and Conductor's setup patch rewrites
            # those records — and every `.${DOMAIN}` in stacks/** — to
            # the dash form. It cannot reach this Python, so Forgejo kept
            # advertising `forgejo.<user>.<base>`, which does not resolve,
            # while it was served at `forgejo-<user>.<base>`; every clone
            # URL a student copied failed. With "." the result is the
            # same dot form as before.
            "FORGEJO_HOST": service_host("forgejo", e.domain or "", e.subdomain_separator),
            "DOMAIN": e.domain or "",
        },
        # 0600, not the 0644 most stacks use. This file carries the
        # runner's registration credential and the database password in
        # cleartext, which is the same reason SFTPGo's env is 0600.
        mode=0o600,
    )


def _render_forgejo_runner(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """The Actions runner. Guard: FORGEJO_RUNNER_SECRET.

    Guarded as hard as any database password. Rendering without it
    would start a runner whose entrypoint calls
    ``create-runner-file --secret ""``, which fails under ``set -e`` and
    hands the restart policy an endless loop — a stack that looks alive
    while its CI can never work.

    ``FORGEJO_INSTANCE_URL`` is the in-cluster address, not the public
    one. The runner reaches the forge through the CI proxy in its own
    stack, and must not depend on the tunnel or on satisfying
    Cloudflare Access, which it cannot do.

    It is ``https`` to a name only this server resolves, and both
    halves are load-bearing (#888). The runner hands this exact URL to
    every job as ``GITHUB_SERVER_URL`` and ``GITHUB_API_URL``, and
    ``scripts/repo-secret.sh`` refuses to send a repository-write
    token to a cleartext URL that is not loopback — so a job on a
    Forgejo runner could not store the R2 credentials its own
    first-time setup generates. ``forgejo-tls`` rather than ``forgejo``
    because the runner sits on two networks and the latter name is
    already the forge itself on one of them; the certificate, issued
    for this name by ``setup.ensure_data_dirs``, would not match it
    either.

    0600 because the file holds the registration credential in
    cleartext, the same reason SFTPGo's env is.
    """
    if _empty(c.forgejo_runner_secret):
        return RenderedEnv(skip_reason="FORGEJO_RUNNER_SECRET required")
    return RenderedEnv(
        env_vars={
            "FORGEJO_RUNNER_SECRET": c.forgejo_runner_secret or "",
            "FORGEJO_INSTANCE_URL": "https://forgejo-tls:3443",
        },
        mode=0o600,
    )


def _render_clickhouse(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    return RenderedEnv(env_vars={"CLICKHOUSE_ADMIN_PASSWORD": c.clickhouse_admin_password or ""})


def _render_trino(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Cross-service references: Trino's catalog connectors need the
    ClickHouse admin password and Postgres password from THEIR
    respective tofu secrets, not Trino's own. Pulls directly from
    the same NexusConfig."""
    return RenderedEnv(
        env_vars={
            "CLICKHOUSE_ADMIN_PASSWORD": c.clickhouse_admin_password or "",
            "POSTGRES_PASSWORD": c.postgres_password or "",
        },
    )


def _render_rustfs(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    return RenderedEnv(
        env_vars={
            "RUSTFS_ACCESS_KEY": "nexus-rustfs",
            "RUSTFS_SECRET_KEY": c.rustfs_root_password or "",
        },
    )


def _render_seaweedfs(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """SeaweedFS: .env + s3.json sidecar with admin identity."""
    s3_json = json.dumps(
        {
            "identities": [
                {
                    "name": "admin",
                    "credentials": [
                        {
                            "accessKey": "nexus-seaweedfs",
                            "secretKey": c.seaweedfs_admin_password or "",
                        },
                    ],
                    "actions": ["Admin", "Read", "Write", "List", "Tagging"],
                },
            ],
        },
        indent=2,
    )
    return RenderedEnv(
        env_vars={
            "SEAWEEDFS_ACCESS_KEY": "nexus-seaweedfs",
            "SEAWEEDFS_SECRET_KEY": c.seaweedfs_admin_password or "",
        },
        sidecars=(SidecarFile(relative_path="s3.json", content=s3_json + "\n"),),
    )


def _render_garage(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Garage: .env (admin token only) + garage.toml sidecar with
    full configuration. The ``root_domain`` values
    (``.s3.garage.localhost`` / ``.web.garage.localhost``) are pinned
    by Garage's CLI bucket-resolution logic — do NOT change without
    auditing that behaviour."""
    toml = f"""# Auto-generated by nexus_deploy.service_env.
metadata_dir = "/var/lib/garage/meta"
data_dir = "/var/lib/garage/data"
db_engine = "lmdb"
replication_factor = 1

rpc_bind_addr = "[::]:3901"
rpc_secret = "{c.garage_rpc_secret or ""}"

[s3_api]
s3_region = "garage"
api_bind_addr = "[::]:3900"
root_domain = ".s3.garage.localhost"

[s3_web]
bind_addr = "[::]:3902"
root_domain = ".web.garage.localhost"

[admin]
api_bind_addr = "[::]:3903"
admin_token = "{c.garage_admin_token or ""}"
"""
    return RenderedEnv(
        env_vars={"GARAGE_ADMIN_TOKEN": c.garage_admin_token or ""},
        sidecars=(SidecarFile(relative_path="garage.toml", content=toml),),
    )


def _render_lakefs(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Two-path: Hetzner S3 backend if all 4 S3 vars set, else local
    blockstore."""
    has_s3 = (
        bool(c.hetzner_s3_server)
        and bool(c.hetzner_s3_region)
        and bool(c.hetzner_s3_access_key)
        and bool(c.hetzner_s3_secret_key)
    )
    db_pass = c.lakefs_db_password or ""
    domain = e.domain or ""
    common = {
        "LAKEFS_DATABASE_TYPE": "postgres",
        "LAKEFS_DATABASE_POSTGRES_CONNECTION_STRING": (
            f"postgres://nexus-lakefs:{db_pass}@lakefs-db:5432/lakefs?sslmode=disable"
        ),
        "LAKEFS_AUTH_ENCRYPT_SECRET_KEY": c.lakefs_encrypt_secret or "",
        # ``s3.`` is the sub-prefix lakefs uses for virtual-host-style
        # S3 routing; it's prepended to whatever the operator-facing
        # ``lakefs`` hostname resolves to. For dot-form tenants the
        # full hostname is ``s3.lakefs.example.com``; for flat-
        # subdomain tenants it's ``s3.lakefs-user1.example.com``.
        "LAKEFS_GATEWAYS_S3_DOMAIN_NAME": (
            f"s3.{service_host('lakefs', domain, e.subdomain_separator)}"
        ),
        "POSTGRES_PASSWORD": db_pass,
    }
    if has_s3:
        s3_block = {
            "LAKEFS_BLOCKSTORE_TYPE": "s3",
            "LAKEFS_BLOCKSTORE_S3_ENDPOINT": f"https://{c.hetzner_s3_server}",
            "LAKEFS_BLOCKSTORE_S3_FORCE_PATH_STYLE": "true",
            "LAKEFS_BLOCKSTORE_S3_DISCOVER_BUCKET_REGION": "false",
            "LAKEFS_BLOCKSTORE_S3_REGION": c.hetzner_s3_region or "",
            "LAKEFS_BLOCKSTORE_S3_CREDENTIALS_ACCESS_KEY_ID": c.hetzner_s3_access_key or "",
            "LAKEFS_BLOCKSTORE_S3_CREDENTIALS_SECRET_ACCESS_KEY": c.hetzner_s3_secret_key or "",
        }
    else:
        s3_block = {
            "LAKEFS_BLOCKSTORE_TYPE": "local",
            "LAKEFS_BLOCKSTORE_LOCAL_PATH": "/data",
        }
    # Order matters for snapshot stability.
    ordered: dict[str, str] = {}
    ordered["LAKEFS_DATABASE_TYPE"] = common["LAKEFS_DATABASE_TYPE"]
    ordered["LAKEFS_DATABASE_POSTGRES_CONNECTION_STRING"] = common[
        "LAKEFS_DATABASE_POSTGRES_CONNECTION_STRING"
    ]
    ordered["LAKEFS_AUTH_ENCRYPT_SECRET_KEY"] = common["LAKEFS_AUTH_ENCRYPT_SECRET_KEY"]
    for k, v in s3_block.items():
        ordered[k] = v
    ordered["LAKEFS_GATEWAYS_S3_DOMAIN_NAME"] = common["LAKEFS_GATEWAYS_S3_DOMAIN_NAME"]
    ordered["POSTGRES_PASSWORD"] = common["POSTGRES_PASSWORD"]
    return RenderedEnv(env_vars=ordered)


def _render_filestash(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Filestash: bcrypt admin password + conditional CONFIG_JSON
    base64.

    Special handling:
    - If admin password is set, hash it with :func:`_bcrypt_password`
      (bcrypt, cost 10, ``$2y$`` format). Escape ``$`` → ``$$`` for
      docker-compose env parsing.
    - Each S3 backend (R2 / Hetzner / External) gates on
      endpoint+access+secret+bucket — empty bucket disables that
      connection (mirrors legacy ``[ -n "$X_BUCKET" ]`` guards).
    - CONFIG_JSON shape matches legacy: ``connections`` list (label
      + type=s3) + ``middleware.identity_provider`` (passthrough,
      direct strategy) + ``middleware.attribute_mapping`` with
      ``related_backend`` (label of first configured backend) and
      ``params`` (per-label dict, with full S3 creds; path encoded
      as ``/<bucket>/`` — leading + trailing slash). The two ``params``
      values are JSON-stringified because Filestash encrypts them
      individually.
    """
    label_r2 = "R2 Datalake"
    label_hetzner = "Hetzner Storage"
    domain = e.domain or ""
    admin_hash = ""
    if not _empty(c.filestash_admin_password):
        raw = _bcrypt_password(c.filestash_admin_password or "")
        admin_hash = raw.replace("$", "$$")
    has_r2 = bool(
        c.r2_data_endpoint and c.r2_data_access_key and c.r2_data_secret_key and c.r2_data_bucket,
    )
    has_hetzner = bool(
        c.hetzner_s3_server
        and c.hetzner_s3_access_key
        and c.hetzner_s3_secret_key
        and c.hetzner_s3_bucket_general,
    )
    has_external = bool(
        c.external_s3_endpoint
        and c.external_s3_access_key
        and c.external_s3_secret_key
        and c.external_s3_bucket,
    )
    has_any_s3 = has_r2 or has_hetzner or has_external

    env_vars = {
        "ADMIN_PASSWORD": admin_hash,
        "DOMAIN": domain,
    }
    if has_any_s3:
        connections: list[dict[str, str]] = []
        params: dict[str, dict[str, str]] = {}
        related_backend = ""
        if has_r2:
            connections.append({"type": "s3", "label": label_r2})
            params[label_r2] = {
                "type": "s3",
                "access_key_id": c.r2_data_access_key or "",
                "secret_access_key": c.r2_data_secret_key or "",
                "endpoint": c.r2_data_endpoint or "",
                "region": "auto",
                "path": f"/{c.r2_data_bucket or ''}/",
            }
            related_backend = label_r2
        if has_hetzner:
            connections.append({"type": "s3", "label": label_hetzner})
            params[label_hetzner] = {
                "type": "s3",
                "access_key_id": c.hetzner_s3_access_key or "",
                "secret_access_key": c.hetzner_s3_secret_key or "",
                "endpoint": f"https://{c.hetzner_s3_server}",
                "region": c.hetzner_s3_region or "",
                "path": f"/{c.hetzner_s3_bucket_general or ''}/",
            }
            if not related_backend:
                related_backend = label_hetzner
        if has_external:
            ext_label = c.external_s3_label or "External Storage"
            connections.append({"type": "s3", "label": ext_label})
            params[ext_label] = {
                "type": "s3",
                "access_key_id": c.external_s3_access_key or "",
                "secret_access_key": c.external_s3_secret_key or "",
                "endpoint": c.external_s3_endpoint or "",
                "region": c.external_s3_region or "",
                "path": f"/{c.external_s3_bucket or ''}/",
            }
            if not related_backend:
                related_backend = ext_label
        config: dict[str, object] = {
            "connections": connections,
            "middleware": {
                "identity_provider": {
                    "type": "passthrough",
                    "params": json.dumps({"strategy": "direct"}),
                },
                "attribute_mapping": {
                    "related_backend": related_backend,
                    "params": json.dumps(params),
                },
            },
        }
        config_b64 = base64.b64encode(json.dumps(config).encode("utf-8")).decode("ascii")
        # Insert CONFIG_JSON BEFORE ADMIN_PASSWORD to match legacy ordering.
        env_vars = {
            "CONFIG_JSON": config_b64,
            "ADMIN_PASSWORD": admin_hash,
            "DOMAIN": domain,
        }
    return RenderedEnv(env_vars=env_vars)


def _render_woodpecker(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Guard: skip if WOODPECKER_AGENT_SECRET is empty.

    Forgejo OAuth client+secret start as empty placeholders (compose
    substitutes ``${WOODPECKER_FORGEJO_CLIENT}`` without ``:-``, so
    the keys MUST exist in .env even before the OAuth phase
    populates them). The real values are appended later by the
    ``_phase_woodpecker_apply`` orchestrator phase."""
    if _empty(c.woodpecker_agent_secret):
        return RenderedEnv(skip_reason="WOODPECKER_AGENT_SECRET empty")
    return RenderedEnv(
        env_vars={
            "DOMAIN": e.domain or "",
            "WOODPECKER_AGENT_SECRET": c.woodpecker_agent_secret or "",
            "WOODPECKER_ADMIN": c.admin_username or "",
            "WOODPECKER_FORGEJO_CLIENT": "",
            "WOODPECKER_FORGEJO_SECRET": "",
        },
    )


def _spark_defaults_conf(c: NexusConfig, *, unity_catalog_enabled: bool) -> str:
    """Render ``spark-defaults.conf`` — per-bucket S3A, plus redaction.

    This file replaced the ``SPARK_HADOOP_fs_s3a_*`` environment block that
    used to sit on all three Spark containers and configured nothing:

        $ docker run --rm --entrypoint sh apache/spark:4.2.0 \\
            -c 'grep -c SPARK_HADOOP /opt/entrypoint.sh'
        0

    That translation is a Bitnami-image feature. The official image does not
    do it, and Spark reads only ``AWS_*`` from the environment. S3 worked
    from Jupyter solely because ``stacks/jupyter/spark-init.py`` reads the
    same variables with ``os.environ.get()`` and applies them by hand.

    Per-bucket (``fs.s3a.bucket.<name>.*``) rather than global, because the
    deployment can reach two stores with different endpoints and different
    credentials. A global ``fs.s3a.endpoint`` would have to be wrong for one
    of them.

    Always returns content, never an empty string: the file is bind-mounted,
    and Docker creates a *directory* at a mount path whose source is
    missing. ``spark-submit`` then fails on a config file that is a
    directory, which reads as a Spark bug rather than a missing render.
    """
    lines = [
        "# Rendered by service_env._render_spark. Do not edit by hand — it is",
        "# regenerated on every deploy. See spark-defaults.conf.template for",
        "# the reviewable shape and the reasoning.",
        "",
        "spark.hadoop.fs.s3a.impl                org.apache.hadoop.fs.s3a.S3AFileSystem",
        "spark.hadoop.fs.s3a.path.style.access   true",
    ]

    hetzner_endpoint = f"https://{c.hetzner_s3_server}" if c.hetzner_s3_server else ""
    # The signing region, which is NOT optional for a custom endpoint even
    # though S3A will start without it. Measured against this deployment:
    # writing to R2 without one fails with
    #
    #   AWSBadRequestException ... Status Code: 400, Request ID: null
    #
    # A bare 400 with a null request id, because R2 rejects the request
    # before it parses it. Hetzner happens to tolerate the omission, which
    # is exactly what makes this worth setting explicitly for both: one
    # store working is not evidence the other will.
    #
    # `auto` is the value Cloudflare documents for R2. For Hetzner the
    # region is the first label of the endpoint host
    # (fsn1.your-objectstorage.com -> fsn1); `auto` also works there, but
    # naming the real region keeps the file honest about what it means.
    hetzner_region = c.hetzner_s3_server.split(".")[0] if c.hetzner_s3_server else ""
    stores = (
        (
            "R2",
            c.r2_data_bucket,
            c.r2_data_endpoint,
            "auto",
            c.r2_data_access_key,
            c.r2_data_secret_key,
        ),
        (
            "Hetzner Object Storage",
            c.hetzner_s3_bucket_general,
            hetzner_endpoint,
            hetzner_region,
            c.hetzner_s3_access_key,
            c.hetzner_s3_secret_key,
        ),
    )
    for label, bucket, endpoint, region, access_key, secret_key in stores:
        # All five or none. A bucket line without credentials would make
        # S3A fall back to the default provider chain and fail against an
        # anonymous request, which is a slower way to learn the same thing.
        if not (bucket and endpoint and region and access_key and secret_key):
            lines += ["", f"# {label}: not configured for this deployment."]
            continue
        # Refuse to pair credentials with a cleartext endpoint. Not a live
        # hole today: tofu/stack/outputs.tf:337 derives the R2 endpoint as
        # `https://${cloudflare_account_id}.r2.cloudflarestorage.com`, and
        # Hetzner's is built as an f-string with the scheme baked in a few
        # lines above. It is here because those two differ in a way that is
        # easy to miss — Hetzner's scheme cannot be wrong by construction,
        # R2's is taken from config verbatim — and because the cost of the
        # asymmetry going unnoticed is an access key and secret travelling
        # in the clear.
        #
        # Raising rather than skipping: an http:// endpoint is a
        # misconfiguration, not an absence. Dropping the store silently
        # would render "R2: not configured for this deployment", which is
        # a false statement about a store that IS configured, just wrongly.
        if not endpoint.startswith("https://"):
            # The scheme, never the endpoint itself. A URL can carry
            # credentials in its userinfo (`http://key:secret@host`) or in
            # a query string, and this exception aborts the deploy — so the
            # message lands in a GitHub Actions log, which is public for
            # this repository. Echoing the value here would leak exactly
            # what the check exists to protect.
            #
            # The operator loses nothing: they set the value, `label` says
            # which store it belongs to, and the config is in front of them.
            scheme = endpoint.split("://", 1)[0] if "://" in endpoint else "(none)"
            raise ServiceEnvError(
                f"{label} endpoint uses scheme {scheme!r}, not https. "
                "Object-storage credentials would be sent in cleartext. "
                "Fix the endpoint rather than removing this check. "
                "(The endpoint is not shown here: this message reaches a "
                "public build log, and a URL can carry credentials.)"
            )
        prefix = f"spark.hadoop.fs.s3a.bucket.{bucket}"
        lines += [
            "",
            f"# {label}",
            f"{prefix}.endpoint          {endpoint}",
            f"{prefix}.endpoint.region   {region}",
            f"{prefix}.access.key        {access_key}",
            f"{prefix}.secret.key        {secret_key}",
        ]

    if unity_catalog_enabled:
        lines += [
            "",
            "# --- Unity Catalog ---------------------------------------------------",
            "# Only written when the unity-catalog stack is enabled. Naming a",
            "# catalog whose server is not running would make every Spark session",
            "# fail at startup rather than only the queries that use it.",
            "#",
            "# Reached as `unitycatalog`, the compose SERVICE name — the container",
            "# is named `unity-catalog`, which is not a DNS alias on app-network.",
            "#",
            "# spark.sql.defaultCatalog is deliberately NOT set: leaving Spark's",
            "# own catalog in place keeps every existing notebook working, and a",
            "# Unity Catalog table is addressed explicitly as unity.<schema>.<table>.",
            "#",
            "# fs.s3 (not just fs.s3a) because Unity Catalog rejects an s3a:// table",
            "# location outright — `Unsupported URI scheme: s3a` — so locations are",
            "# s3:// and something has to serve that scheme.",
            "spark.sql.catalog.unity                 io.unitycatalog.spark.UCSingleCatalog",
            "spark.sql.catalog.unity.uri             http://unitycatalog:8080",
            # Empty value, written as a bare key. server.authorization=disable in
            # the unity-catalog stack, so there is no token to send — but the
            # connector reads the property, and an absent one is not the same as
            # an empty one.
            "spark.sql.catalog.unity.token",
            "spark.sql.extensions                    io.delta.sql.DeltaSparkSessionExtension",
            "spark.sql.catalog.spark_catalog         org.apache.spark.sql.delta.catalog.DeltaCatalog",
            "spark.hadoop.fs.s3.impl                 org.apache.hadoop.fs.s3a.S3AFileSystem",
        ]

    lines += [
        "",
        "# Spark's default is (?i)secret|password|token, which redacts",
        "# fs.s3a.secret.key and leaves fs.s3a.access.key visible. The master UI",
        "# on 8088 renders the environment page for every running application.",
        "spark.redaction.regex   (?i)secret|password|token|access[._]?key|credential",
        "",
    ]
    return "\n".join(lines)


def _render_spark(
    c: NexusConfig, e: BootstrapEnv, *, unity_catalog_enabled: bool = False
) -> RenderedEnv:
    """Spark: worker sizing in .env, object storage and catalog in a sidecar.

    ``unity_catalog_enabled`` comes from the cross-spec branch in
    :func:`render_all_env_files` -- the same route ``jupyter`` uses for
    ``spark_enabled``. It cannot be read from ``NexusConfig``, which carries
    credentials rather than the enabled-service list.
    """
    del e  # not used; signature uniform across renderers
    conf = _spark_defaults_conf(c, unity_catalog_enabled=unity_catalog_enabled)
    return RenderedEnv(
        env_vars={
            "SPARK_WORKER_CORES": "2",
            "SPARK_WORKER_MEMORY": "3g",
            # A digest of the file below, and the only reason it is here.
            #
            # Spark reads spark-defaults.conf ONCE, at process start. The
            # compose file mounts the whole conf/ DIRECTORY, so changing a file
            # inside it does not change the service definition -- and
            # `docker compose up -d` leaves a running container alone. The
            # deploy then reports success while the cluster runs the previous
            # configuration, indefinitely.
            #
            # Measured on a live deployment: unity-catalog was enabled between
            # two spin-ups, the second wrote the catalog block at 17:36, and
            # spark-connect was still the container started at 17:30. Every
            # query answered `SCHEMA_NOT_FOUND` until the container was
            # restarted by hand. The same failure applies to the R2 and Hetzner
            # credentials this file carries: rotate them under a running Spark
            # and object storage goes silently dead.
            #
            # Putting the digest in .env makes the change visible to compose,
            # which then recreates the containers -- exactly when the
            # configuration changed, and never otherwise. Verified both ways
            # against a minimal stack: an unchanged .env left the container id
            # untouched, a changed one produced a new container.
            #
            # Cheaper and less error-prone than a force-recreate in the deploy,
            # which would restart Spark on every run whether or not anything
            # changed, and which someone has to remember to keep wired up.
            "SPARK_CONF_HASH": hashlib.sha256(conf.encode("utf-8")).hexdigest()[:16],
        },
        sidecars=(
            SidecarFile(
                # Into conf/, because the compose file mounts the DIRECTORY
                # rather than this file. A single-file bind mount pins the
                # inode, and the deploy's rsync replaces files rather than
                # rewriting them — so the container would keep reading the
                # copy it saw at creation time, for as long as it lived.
                #
                # Measured on a live deployment before the change: host
                # inode 260308 written at 20:00:41 carrying the fix, while
                # `docker exec spark-connect stat` reported inode 260310
                # from 15:48:40 without it. The deploy reported success and
                # the cluster ran the previous configuration.
                #
                # Safe here specifically: /opt/spark/conf does not exist in
                # apache/spark:4.2.0 (checked), so mounting over it hides
                # nothing. That is not true of every image — unity-catalog
                # mounts a single file for exactly the opposite reason.
                relative_path="conf/spark-defaults.conf",
                content=conf,
                # mode 0o644, NOT 0o600, and the credentials in this file
                # do not change that. Same constraint as Grafana's
                # prometheus.yml a few hundred lines above: the file is
                # bind-mounted into containers that run as a non-root UID
                # — verified, `id` inside nexus-spark reports
                # uid=185(spark) — while the host-side copy is owned by
                # the deploy user. A 0o600 file would be unreadable inside
                # the container, and Spark would fail at startup on its
                # own config.
                #
                # Secrecy therefore rests on the host-access barrier, as
                # it does for prometheus.yml: reaching the file at all
                # requires SSH, which sits behind the Cloudflare Tunnel
                # and email OTP.
                mode=0o644,
            ),
        ),
    )


def _render_flink(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    s3_endpoint = f"https://{c.hetzner_s3_server}" if c.hetzner_s3_server else ""
    return RenderedEnv(
        env_vars={
            "HETZNER_S3_ENDPOINT": s3_endpoint,
            "HETZNER_S3_ACCESS_KEY": c.hetzner_s3_access_key or "",
            "HETZNER_S3_SECRET_KEY": c.hetzner_s3_secret_key or "",
            "HETZNER_S3_BUCKET": c.hetzner_s3_bucket_general or "",
            "FLINK_TASKMANAGER_SLOTS": "2",
        },
    )


def _render_dinky(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Dinky: admin password optional. If empty, the .env is still
    rendered (dinky uses its own internal default password); no
    operator warning is plumbed through — Dinky's first-login flow
    forces a password change anyway."""
    return RenderedEnv(env_vars={"DINKY_ADMIN_PASSWORD": c.dinky_admin_password or ""})


def _render_jupyter(c: NexusConfig, e: BootstrapEnv, *, spark_enabled: bool) -> RenderedEnv:
    """Jupyter: SPARK_MASTER conditional on whether the spark stack
    is enabled.

    The ``spark_enabled`` arg is injected by :func:`render_all_env_files`
    so the render function stays pure (no global state)."""
    spark_master = "spark://spark-master:7077" if spark_enabled else "local[*]"
    s3_endpoint = f"https://{c.hetzner_s3_server}" if c.hetzner_s3_server else ""
    return RenderedEnv(
        env_vars={
            "SPARK_MASTER": spark_master,
            "HETZNER_S3_ENDPOINT": s3_endpoint,
            "HETZNER_S3_ACCESS_KEY": c.hetzner_s3_access_key or "",
            "HETZNER_S3_SECRET_KEY": c.hetzner_s3_secret_key or "",
            "HETZNER_S3_BUCKET": c.hetzner_s3_bucket_general or "",
        },
    )


def _render_marimo(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Marimo: HETZNER_S3_* land in ``.infisical.env`` via the
    secret-sync block (same pattern as Jupyter), and the Forgejo
    workspace coordinates land in ``.env`` via
    :func:`append_forgejo_workspace_block` AFTER this render runs.

    This render itself emits no env vars — but it MUST exist so
    that ``stacks/marimo/.env`` is created (even if empty); without
    a base file, the Forgejo-append helper sees ``not env_path.exists()``
    and silently skips, leaving Marimo with no ``FORGEJO_REPO_URL`` /
    ``FORGEJO_USERNAME`` / ``FORGEJO_PASSWORD`` / ``REPO_NAME`` plumbed
    through to the container — the bug the user observed in
    initial-setup test surfaced — Marimo wasn't connected to Forgejo
    and the workspace repo wasn't visible in the Marimo UI.

    SPARK_CONNECT_URL is hardcoded in stacks/marimo/docker-compose.yml's
    ``environment:`` block at ``sc://spark-connect:15002``. Compose
    gives ``environment:`` precedence over values coming from
    ``env_file:`` (.env / .infisical.env), so:
      - We deliberately don't write SPARK_CONNECT_URL to .env here.
      - Setting it as an Infisical secret would land in
        ``.infisical.env`` but be SHADOWED by the compose
        ``environment:`` value — Infisical override won't actually
        take effect.
    To swap clusters, edit the ``SPARK_CONNECT_URL`` line in
    stacks/marimo/docker-compose.yml directly (or override it with
    a docker-compose.override.yml) — there is no env-file path that
    can replace the value.
    """
    del c, e  # no derived vars at the moment; the file is intentionally minimal
    return RenderedEnv(env_vars={})


def _render_code_server(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """code-server: Forgejo-append pattern (like Marimo).

    The ``.env`` file is unconditionally created so
    :func:`append_forgejo_workspace_block` can append the Forgejo workspace
    block — same bug-class fix as the Marimo placeholder (commit
    fb586ab). Without the .env file, the Forgejo-append step silently
    skips and the entrypoint can't clone the workspace repo.

    All other code-server config lives in the docker-compose.yml's
    entrypoint (clone logic, --auth flag, extension-seed-on-first-start
    copy) or in the image (dbt venv, DuckDB CLI).
    """
    del c, e  # no derived vars
    return RenderedEnv(env_vars={})


def _render_s3manager(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """s3manager consumes generic ACCESS_KEY_ID / SECRET_ACCESS_KEY /
    REGION / ENDPOINT (not Hetzner-prefixed)."""
    return RenderedEnv(
        env_vars={
            "ACCESS_KEY_ID": c.hetzner_s3_access_key or "",
            "SECRET_ACCESS_KEY": c.hetzner_s3_secret_key or "",
            "REGION": c.hetzner_s3_region or "",
            "ENDPOINT": c.hetzner_s3_server or "",
            "USE_SSL": "true",
        },
    )


def _render_wikijs(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Guard: WIKIJS_DB_PASS must be non-empty."""
    if _empty(c.wikijs_db_password):
        return RenderedEnv(skip_reason="WIKIJS_DB_PASS empty")
    return RenderedEnv(env_vars={"WIKIJS_DB_PASSWORD": c.wikijs_db_password or ""})


def _render_appsmith(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Dual guard: APPSMITH_ENCRYPTION_PASSWORD AND _SALT both required."""
    if _empty(c.appsmith_encryption_password) or _empty(c.appsmith_encryption_salt):
        return RenderedEnv(
            skip_reason="APPSMITH_ENCRYPTION_PASSWORD + _SALT both required",
        )
    return RenderedEnv(
        env_vars={
            "APPSMITH_ENCRYPTION_PASSWORD": c.appsmith_encryption_password or "",
            "APPSMITH_ENCRYPTION_SALT": c.appsmith_encryption_salt or "",
            "APPSMITH_DISABLE_TELEMETRY": "true",
            "APPSMITH_DISABLE_INTERCOM": "true",
        },
    )


def _render_nocodb(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Triple guard: DB_PASS + ADMIN_PASS + JWT_SECRET all required."""
    if (
        _empty(c.nocodb_db_password)
        or _empty(c.nocodb_admin_password)
        or _empty(c.nocodb_jwt_secret)
    ):
        return RenderedEnv(skip_reason="NOCODB_DB_PASS + _ADMIN_PASS + _JWT_SECRET all required")
    db_pass = c.nocodb_db_password or ""
    return RenderedEnv(
        env_vars={
            "NC_DB": f"pg://nocodb-db:5432?u=nexus-nocodb&p={db_pass}&d=nocodb",
            "NC_AUTH_JWT_SECRET": c.nocodb_jwt_secret or "",
            "NC_ADMIN_EMAIL": e.admin_email or "",
            "NC_ADMIN_PASSWORD": c.nocodb_admin_password or "",
            "NC_PUBLIC_URL": f"https://{service_host('nocodb', e.domain or '', e.subdomain_separator)}",
            "NOCODB_DB_PASSWORD": db_pass,
        },
    )


def _render_dify(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Dual guard: DIFY_DB_PASS + DIFY_ADMIN_PASS both required."""
    if _empty(c.dify_db_password) or _empty(c.dify_admin_password):
        return RenderedEnv(skip_reason="DIFY_DB_PASS + _ADMIN_PASS both required")
    return RenderedEnv(
        env_vars={
            "DIFY_DB_PASSWORD": c.dify_db_password or "",
            "DIFY_REDIS_PASSWORD": c.dify_redis_password or "",
            "DIFY_SECRET_KEY": c.dify_secret_key or "",
            "DIFY_ADMIN_PASSWORD": c.dify_admin_password or "",
            "DIFY_WEAVIATE_API_KEY": c.dify_weaviate_api_key or "",
            "DIFY_SANDBOX_API_KEY": c.dify_sandbox_api_key or "",
            "DIFY_PLUGIN_DAEMON_KEY": c.dify_plugin_daemon_key or "",
            "DIFY_PLUGIN_INNER_API_KEY": c.dify_plugin_inner_api_key or "",
        },
    )


# ---------------------------------------------------------------------------
# Spec table — order is stable across releases for snapshot diffs.
# ---------------------------------------------------------------------------


# Wrapper for cross-spec dependencies. Jupyter needs the spark-enabled
# flag, which can't be baked into a static EnvSpec because it depends
# on which OTHER stacks the operator has enabled. The placeholder sits
# in _SPECS for ordering; the real render is invoked via the
# cross-spec branch inside render_all_env_files below.
def _placeholder_jupyter(c: NexusConfig, e: BootstrapEnv) -> RenderedEnv:
    """Never invoked at runtime — see render_all_env_files."""
    raise NotImplementedError(
        "jupyter render needs spark_enabled context; should be dispatched via "
        "the cross-spec branch in render_all_env_files, not via this placeholder",
    )


_SPECS: tuple[EnvSpec, ...] = (
    EnvSpec("infisical", _is_enabled("infisical"), _render_infisical),
    EnvSpec("grafana", _is_enabled("grafana"), _render_grafana),
    EnvSpec("dagster", _is_enabled("dagster"), _render_dagster),
    EnvSpec("kestra", _is_enabled("kestra"), _render_kestra),
    EnvSpec("cloudbeaver", _is_enabled("cloudbeaver"), _render_cloudbeaver),
    EnvSpec("meilisearch", _is_enabled("meilisearch"), _render_meilisearch),
    EnvSpec("hedgedoc", _is_enabled("hedgedoc"), _render_hedgedoc),
    EnvSpec("planka", _is_enabled("planka"), _render_planka),
    EnvSpec("postgrest", _is_enabled("postgrest"), _render_postgrest),
    EnvSpec("litellm", _is_enabled("litellm"), _render_litellm),
    EnvSpec("lakekeeper", _is_enabled("lakekeeper"), _render_lakekeeper),
    EnvSpec("mlflow", _is_enabled("mlflow"), _render_mlflow),
    EnvSpec("cube", _is_enabled("cube"), _render_cube),
    EnvSpec(
        "datacontract-api",
        _is_enabled("datacontract-api"),
        _render_datacontract_api,
    ),
    EnvSpec(
        "datacontract-editor",
        _is_enabled("datacontract-editor"),
        _render_datacontract_editor,
    ),
    EnvSpec("duckdb", _is_enabled("duckdb"), _render_duckdb),
    EnvSpec("apicurio", _is_enabled("apicurio"), _render_apicurio),
    EnvSpec("streamlit", _is_enabled("streamlit"), _render_streamlit),
    EnvSpec("shiny", _is_enabled("shiny"), _render_shiny),
    EnvSpec("cassandra", _is_enabled("cassandra"), _render_cassandra),
    EnvSpec("hive-metastore", _is_enabled("hive-metastore"), _render_hive_metastore),
    EnvSpec("mindsdb", _is_enabled("mindsdb"), _render_mindsdb),
    EnvSpec("hue", _is_enabled("hue"), _render_hue),
    EnvSpec("keycloak", _is_enabled("keycloak"), _render_keycloak),
    EnvSpec("langfuse", _is_enabled("langfuse"), _render_langfuse),
    EnvSpec("airflow", _is_enabled("airflow"), _render_airflow),
    EnvSpec("unity-catalog", _is_enabled("unity-catalog"), _render_unity_catalog),
    EnvSpec("nussknacker", _is_enabled("nussknacker"), _render_nussknacker),
    EnvSpec("influxdb", _is_enabled("influxdb"), _render_influxdb),
    EnvSpec("qdrant", _is_enabled("qdrant"), _render_qdrant),
    EnvSpec("langflow", _is_enabled("langflow"), _render_langflow),
    EnvSpec("label-studio", _is_enabled("label-studio"), _render_label_studio),
    EnvSpec("memgraph", _is_enabled("memgraph"), _render_memgraph),
    EnvSpec("ollama", _is_enabled("ollama"), _render_ollama),
    EnvSpec("flowise", _is_enabled("flowise"), _render_flowise),
    EnvSpec("open-notebook", _is_enabled("open-notebook"), _render_open_notebook),
    EnvSpec("nifi", _is_enabled("nifi"), _render_nifi),
    EnvSpec("starrocks", _is_enabled("starrocks"), _render_starrocks),
    EnvSpec("bytebase", _is_enabled("bytebase"), _render_bytebase),
    EnvSpec("hasura", _is_enabled("hasura"), _render_hasura),
    EnvSpec("valkey", _is_enabled("valkey"), _render_valkey),
    EnvSpec("paradedb", _is_enabled("paradedb"), _render_paradedb),
    EnvSpec("docling", _is_enabled("docling"), _render_docling),
    EnvSpec("lightdash", _is_enabled("lightdash"), _render_lightdash),
    EnvSpec("ray", _is_enabled("ray"), _render_ray),
    EnvSpec("mathesar", _is_enabled("mathesar"), _render_mathesar),
    EnvSpec("dremio", _is_enabled("dremio"), _render_dremio),
    EnvSpec("anythingllm", _is_enabled("anythingllm"), _render_anythingllm),
    EnvSpec("mssql", _is_enabled("mssql"), _render_mssql),
    EnvSpec("conduit", _is_enabled("conduit"), _render_conduit),
    EnvSpec("rabbitmq", _is_enabled("rabbitmq"), _render_rabbitmq),
    EnvSpec("mosquitto", _is_enabled("mosquitto"), _render_mosquitto),
    EnvSpec("node-red", _is_enabled("node-red"), _render_node_red),
    EnvSpec("mysql", _is_enabled("mysql"), _render_mysql),
    EnvSpec("rstudio", _is_enabled("rstudio"), _render_rstudio),
    EnvSpec("nats", _is_enabled("nats"), _render_nats),
    EnvSpec("openbao", _is_enabled("openbao"), _render_openbao),
    EnvSpec("jena-fuseki", _is_enabled("jena-fuseki"), _render_jena_fuseki),
    EnvSpec("zeppelin", _is_enabled("zeppelin"), _render_zeppelin),
    EnvSpec("searxng", _is_enabled("searxng"), _render_searxng),
    EnvSpec("surrealdb", _is_enabled("surrealdb"), _render_surrealdb),
    EnvSpec("bookstack", _is_enabled("bookstack"), _render_bookstack),
    EnvSpec("dragonfly", _is_enabled("dragonfly"), _render_dragonfly),
    EnvSpec("oracle", _is_enabled("oracle"), _render_oracle),
    EnvSpec("arcadedb", _is_enabled("arcadedb"), _render_arcadedb),
    EnvSpec("milvus", _is_enabled("milvus"), _render_milvus),
    EnvSpec("fluss", _is_enabled("fluss"), _render_fluss),
    EnvSpec("pinot", _is_enabled("pinot"), _render_pinot),
    EnvSpec("druid", _is_enabled("druid"), _render_druid),
    EnvSpec("datahub", _is_enabled("datahub"), _render_datahub),
    EnvSpec("baserow", _is_enabled("baserow"), _render_baserow),
    EnvSpec("directus", _is_enabled("directus"), _render_directus),
    EnvSpec("grist", _is_enabled("grist"), _render_grist),
    EnvSpec("phoenix", _is_enabled("phoenix"), _render_phoenix),
    EnvSpec("zenml", _is_enabled("zenml"), _render_zenml),
    EnvSpec("testgen", _is_enabled("testgen"), _render_testgen),
    EnvSpec("entropy-data", _is_enabled("entropy-data"), _render_entropy_data),
    EnvSpec("marmot", _is_enabled("marmot"), _render_marmot),
    EnvSpec("evidently", _is_enabled("evidently"), _render_evidently),
    EnvSpec("odd-platform", _is_enabled("odd-platform"), _render_odd_platform),
    EnvSpec("neo4j", _is_enabled("neo4j"), _render_neo4j),
    EnvSpec("mongodb", _is_enabled("mongodb"), _render_mongodb),
    EnvSpec("temporal", _is_enabled("temporal"), _render_temporal),
    EnvSpec("questdb", _is_enabled("questdb"), _render_questdb),
    EnvSpec("opensearch", _is_enabled("opensearch"), _render_opensearch),
    EnvSpec("marquez", _is_enabled("marquez"), _render_marquez),
    EnvSpec("evidence", _is_enabled("evidence"), _render_evidence),
    EnvSpec("mage", _is_enabled("mage"), _render_mage),
    EnvSpec("sftpgo", _is_enabled("sftpgo"), _render_sftpgo),
    EnvSpec("redpanda-console", _is_enabled("redpanda-console"), _render_redpanda_console),
    EnvSpec("hoppscotch", _is_enabled("hoppscotch"), _render_hoppscotch),
    EnvSpec("meltano", _is_enabled("meltano"), _render_meltano),
    EnvSpec("soda", _is_enabled("soda"), _render_soda),
    EnvSpec("postgres", _is_enabled("postgres"), _render_postgres),
    EnvSpec("pg-ducklake", _is_enabled("pg-ducklake"), _render_pg_ducklake),
    EnvSpec("timescaledb", _is_enabled("timescaledb"), _render_timescaledb),
    EnvSpec("pgadmin", _is_enabled("pgadmin"), _render_pgadmin),
    EnvSpec("prefect", _is_enabled("prefect"), _render_prefect),
    EnvSpec("windmill", _is_enabled("windmill"), _render_windmill),
    EnvSpec("superset", _is_enabled("superset"), _render_superset),
    EnvSpec("openmetadata", _is_enabled("openmetadata"), _render_openmetadata),
    EnvSpec("gitea", _is_enabled("gitea"), _render_gitea),
    EnvSpec("forgejo", _is_enabled("forgejo"), _render_forgejo),
    EnvSpec("forgejo-runner", _is_enabled("forgejo-runner"), _render_forgejo_runner),
    EnvSpec("clickhouse", _is_enabled("clickhouse"), _render_clickhouse),
    EnvSpec("trino", _is_enabled("trino"), _render_trino),
    EnvSpec("rustfs", _is_enabled("rustfs"), _render_rustfs),
    EnvSpec("seaweedfs", _is_enabled("seaweedfs"), _render_seaweedfs),
    EnvSpec("garage", _is_enabled("garage"), _render_garage),
    EnvSpec("lakefs", _is_enabled("lakefs"), _render_lakefs),
    EnvSpec("filestash", _is_enabled("filestash"), _render_filestash),
    EnvSpec("woodpecker", _is_enabled("woodpecker"), _render_woodpecker),
    EnvSpec("spark", _is_enabled("spark"), _render_spark),
    EnvSpec("flink", _is_enabled("flink"), _render_flink),
    EnvSpec("dinky", _is_enabled("dinky"), _render_dinky),
    EnvSpec("jupyter", _is_enabled("jupyter"), _placeholder_jupyter),  # closure-replaced
    EnvSpec("marimo", _is_enabled("marimo"), _render_marimo),
    EnvSpec("code-server", _is_enabled("code-server"), _render_code_server),
    EnvSpec("s3manager", _is_enabled("s3manager"), _render_s3manager),
    EnvSpec("wikijs", _is_enabled("wikijs"), _render_wikijs),
    EnvSpec("appsmith", _is_enabled("appsmith"), _render_appsmith),
    EnvSpec("nocodb", _is_enabled("nocodb"), _render_nocodb),
    EnvSpec("dify", _is_enabled("dify"), _render_dify),
)


# ---------------------------------------------------------------------------
# Atomic write + orchestration
# ---------------------------------------------------------------------------


def _format_env_line(key: str, value: str) -> str:
    """Render a single ``KEY=value`` line: no quoting, value as-is,
    newline-terminated.

    Values containing newlines or shell meta-characters are caught
    at the NexusConfig validation layer (random_password resources
    don't produce newlines, so the unquoted form is safe).
    """
    return f"{key}={value}\n"


def _render_env_file_content(env_vars: dict[str, str]) -> str:
    """Build the full ``.env`` file content from the dict."""
    return "".join(_format_env_line(k, v) for k, v in env_vars.items())


def _atomic_write(target: Path, content: str, *, mode: int = 0o644) -> None:
    """Write content to target atomically. mkstemp in same dir +
    fchmod + fdopen + replace. Same pattern as
    :func:`setup.configure_ssh`."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_str)
    fd_owned_by_caller = True
    try:
        try:
            os.fchmod(fd, mode)
        except Exception:
            os.close(fd)
            fd_owned_by_caller = False
            raise
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            fd_owned_by_caller = False
            f.write(content)
        tmp_path.replace(target)
    except Exception:
        if fd_owned_by_caller:
            with contextlib.suppress(OSError):
                os.close(fd)
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def render_all_env_files(
    config: NexusConfig,
    env: BootstrapEnv,
    enabled: list[str],
    *,
    stacks_dir: Path,
) -> ServiceEnvResult:
    """For each spec where ``enabled_check`` returns True, call its
    render function and write the result.

    Returns counts (rendered, skipped, failed). Hard-fail conditions
    (SFTPGo with empty password) raise :class:`ServiceEnvError` —
    the caller (CLI) maps to rc=2.

    An empty ``env.domain`` is refused here, once, rather than in each
    renderer. ``service_host`` returns the bare prefix for an empty domain
    -- deliberately, and pinned by tests in ``test_config.py`` -- so a
    renderer would write ``https://kestra`` or ``https://langfuse``. That
    value is non-empty, so the compose files' ``${VAR:?}`` accepts it and
    the container starts healthy with every link, redirect and issuer
    pointing at a hostname no browser resolves.

    Both entry points already require DOMAIN (``run_pipeline`` and the
    ``service-env`` CLI), so this rejects nothing either of them accepts.
    What it closes is every other caller, and the orchestrator phase, whose
    own protection is a check two layers up in ``run_pipeline``. A new
    renderer does not need its own DOMAIN guard; ``_render_keycloak`` and
    ``_render_airflow`` keep theirs because their error messages name the
    stack-specific consequence (#863).
    """
    enabled_services = [spec.service_name for spec in _SPECS if spec.enabled_check(enabled)]
    if not (env.domain or "").strip() and enabled_services:
        if len(enabled_services) == 1:
            svc = enabled_services[0]
            raise ServiceEnvError(
                f"{svc} enabled but DOMAIN is empty — service URLs would render as "
                f"a bare name such as `https://{svc}`, which the containers accept at startup "
                "and then use in every link and redirect. Set DOMAIN before "
                "rendering service env files.",
            )
        services_str = ", ".join(sorted(enabled_services))
        raise ServiceEnvError(
            f"Services are enabled ({services_str}) but DOMAIN is empty — service URLs "
            "would render as bare names such as `https://<service>`, which the containers "
            "accept at startup and then use in every link and redirect. Set DOMAIN before "
            "rendering service env files.",
        )

    results: list[ServiceRenderResult] = []
    spark_enabled = "spark" in enabled
    # Spark only names the Unity Catalog server when that stack is actually
    # deployed; see _spark_defaults_conf for why a dangling catalog is worse
    # than no catalog.
    unity_catalog_enabled = "unity-catalog" in enabled
    # Grafana renders ``prometheus.yml`` from a template that lives
    # alongside the docker-compose at ``stacks_dir/grafana/``. Read it
    # ONCE here so the renderer stays a pure (config, env) → result
    # function and operationally works regardless of where the package
    # was installed from. If grafana is enabled, the template MUST be
    # in stacks_dir — silent fallback to a repo-relative loader would
    # either fail with a confusing site-packages path or render from
    # a totally different file than the operator is editing.
    prometheus_template: str | None = None
    if "grafana" in enabled:
        template_path = stacks_dir / "grafana" / "prometheus.yml.template"
        try:
            prometheus_template = template_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ServiceEnvError(
                f"grafana enabled but prometheus.yml.template is unreadable at "
                f"{template_path} ({type(exc).__name__}). The template ships with "
                "stacks/grafana/ and must be present in the stacks_dir passed to "
                "render_all_env_files. Restore the file (re-clone the repo or "
                "git checkout stacks/grafana/prometheus.yml.template) or disable "
                "grafana before retrying.",
            ) from exc

    # LiteLLM: same template-loading pattern as Grafana — config.yaml
    # lives at stacks_dir/litellm/config.yaml.template (operator-editable
    # source of truth) and the renderer copies it to the generated
    # config.yaml. Fail-fast if grafana-style: template MUST be present
    # when the service is enabled.
    litellm_config_template: str | None = None
    if "litellm" in enabled:
        litellm_template_path = stacks_dir / "litellm" / "config.yaml.template"
        try:
            litellm_config_template = litellm_template_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ServiceEnvError(
                f"litellm enabled but config.yaml.template is unreadable at "
                f"{litellm_template_path} ({type(exc).__name__}). The template "
                "ships with stacks/litellm/ and must be present in the "
                "stacks_dir passed to render_all_env_files. Restore the file "
                "(re-clone the repo or git checkout "
                "stacks/litellm/config.yaml.template) or disable litellm "
                "before retrying.",
            ) from exc

    for spec in _SPECS:
        if not spec.enabled_check(enabled):
            results.append(
                ServiceRenderResult(service=spec.service_name, status="skipped-not-enabled"),
            )
            continue

        # Cross-spec dependencies: jupyter needs spark_enabled, grafana
        # needs the prometheus.yml.template loaded from stacks_dir.
        if spec.service_name == "jupyter":
            rendered = _render_jupyter(config, env, spark_enabled=spark_enabled)
        elif spec.service_name == "spark":
            rendered = _render_spark(config, env, unity_catalog_enabled=unity_catalog_enabled)
        elif spec.service_name == "grafana":
            rendered = _render_grafana(config, env, prometheus_template=prometheus_template)
        elif spec.service_name == "litellm":
            rendered = _render_litellm(config, env, litellm_config_template=litellm_config_template)
        elif spec.service_name == "open-notebook":
            rendered = _render_open_notebook(config, env, crawl4ai_enabled="crawl4ai" in enabled)
        else:
            rendered = spec.render(config, env)

        if rendered.skip_reason is not None:
            results.append(
                ServiceRenderResult(
                    service=spec.service_name,
                    status="skipped-guard",
                    detail=rendered.skip_reason,
                ),
            )
            continue

        # Write the .env file (overwrite).
        env_path = stacks_dir / spec.service_name / ".env"
        env_content = _render_env_file_content(rendered.env_vars)
        try:
            _atomic_write(env_path, env_content, mode=rendered.mode)
            for sidecar in rendered.sidecars:
                sidecar_path = stacks_dir / spec.service_name / sidecar.relative_path
                _atomic_write(sidecar_path, sidecar.content, mode=sidecar.mode)
        except OSError as exc:
            results.append(
                ServiceRenderResult(
                    service=spec.service_name,
                    status="failed",
                    detail=f"write failure ({type(exc).__name__})",
                ),
            )
            continue

        results.append(ServiceRenderResult(service=spec.service_name, status="rendered"))

    return ServiceEnvResult(services=tuple(results))


# ---------------------------------------------------------------------------
# Forgejo workspace block (append-mode for jupyter / marimo / code-server /
# meltano / prefect when Forgejo is enabled).
# ---------------------------------------------------------------------------

# FORGEJO_REPO_URL here is the INTERNAL url (http://forgejo:3000/...),
# which is what the containers clone over the Docker network and what
# their `.netrc` line `machine forgejo` authenticates against. The
# public git-proxy url lives in Infisical under the distinct name
# FORGEJO_REPO_URL_PUBLIC — sharing the bare name meant the Infisical
# copy overwrote this one inside the containers, because compose reads
# .infisical.env after .env. See #694.
#
# Do NOT rename FORGEJO_REPO_URL here: examples/workspace-seeds/prefect/
# prefect.yaml reads it, and seeded files are create-only, so existing
# user repos would keep the old name and break.

# Marker pair for idempotent strip+append. Block markers are pinned
# strings: ``_strip_forgejo_block()`` finds (and removes) any block a
# previous run wrote before appending the new one. Diverging markers
# would cause re-runs to stack a second block.
_FORGEJO_BLOCK_BEGIN = "# >>> Forgejo workspace repo (auto-generated, do not edit)"
_FORGEJO_BLOCK_END = "# <<< Forgejo workspace repo"

# Services that get the Forgejo block appended.
_FORGEJO_APPEND_TARGETS: tuple[str, ...] = (
    "jupyter",
    "marimo",
    "code-server",
    "meltano",
    "prefect",
    "streamlit",
    "shiny",
)


@dataclass(frozen=True)
class ForgejoWorkspaceConfig:
    """Inputs for the Forgejo workspace block append.

    Captures the result of the workspace-coords + credentials
    derivation. The orchestrator computes these BEFORE calling
    :func:`append_forgejo_workspace_block` since they depend on
    mirror-mode + user-vs-admin selection.
    """

    forgejo_repo_url: str
    forgejo_username: str
    forgejo_password: str
    git_author_name: str
    git_author_email: str
    repo_name: str
    # Default branch of the workspace repo. Derived from the
    # mirrored upstream's default-branch detection in
    # :mod:`nexus_deploy.workspace_coords` (stays "main" for
    # non-mirrored workspaces). Used by stacks whose runtime needs the
    # explicit branch — e.g. the Prefect manifest's `pull:` step
    # which calls `git_clone(repository=..., branch=$WORKSPACE_BRANCH)`.
    # Fresh installs still get a working clone via the env-var
    # default in the seed manifest if this field were ever empty.
    workspace_branch: str = "main"
    # Internal clone URLs of the read-only course repositories, one per
    # GH_MIRROR_REPOS entry. The git-integrated stacks clone each into a
    # ``course/`` directory next to the workspace and reset it to the
    # mirror's head on every start; see their compose entrypoints. Empty
    # when the stack has no course repositories.
    course_repo_urls: tuple[str, ...] = ()


def _strip_forgejo_block(content: str) -> str:
    """Remove any existing ``# >>> Forgejo workspace ...`` to ``# <<<``
    block (idempotent re-run)."""
    pattern = re.compile(
        rf"\n?{re.escape(_FORGEJO_BLOCK_BEGIN)}.*?{re.escape(_FORGEJO_BLOCK_END)}\n?",
        re.DOTALL,
    )
    stripped = pattern.sub("\n", content).rstrip()
    # Not `content` — an .env that held nothing but the block strips to
    # the empty string, and appending a newline to that leaves a lone
    # "\n" for the caller to write a blank first line onto.
    return stripped + "\n" if stripped else ""


def _render_forgejo_workspace_block(cfg: ForgejoWorkspaceConfig) -> str:
    """Render the marker-wrapped Forgejo workspace block."""
    return f"""\
{_FORGEJO_BLOCK_BEGIN}
FORGEJO_URL=http://forgejo:3000
FORGEJO_REPO_URL={cfg.forgejo_repo_url}
FORGEJO_USERNAME={cfg.forgejo_username}
FORGEJO_PASSWORD={cfg.forgejo_password}
GIT_AUTHOR_NAME={cfg.git_author_name}
GIT_AUTHOR_EMAIL={cfg.git_author_email}
GIT_COMMITTER_NAME={cfg.git_author_name}
GIT_COMMITTER_EMAIL={cfg.git_author_email}
REPO_NAME={cfg.repo_name}
WORKSPACE_BRANCH={cfg.workspace_branch}
COURSE_REPO_URLS={",".join(cfg.course_repo_urls)}
{_FORGEJO_BLOCK_END}
"""


def append_forgejo_workspace_block(
    cfg: ForgejoWorkspaceConfig,
    enabled: list[str],
    *,
    stacks_dir: Path,
) -> tuple[str, ...]:
    """For each git-integrated service in :data:`_FORGEJO_APPEND_TARGETS`
    that is in the enabled list, idempotently strip + append the
    Forgejo workspace block to its ``.env`` file.

    Returns the tuple of services that got the block appended.
    """
    block = _render_forgejo_workspace_block(cfg)
    appended: list[str] = []
    for svc in _FORGEJO_APPEND_TARGETS:
        if svc not in enabled:
            continue
        env_path = stacks_dir / svc / ".env"
        if not env_path.exists():
            # Service is enabled but its main render didn't run (maybe
            # spec-not-found; skip gracefully).
            continue
        existing = env_path.read_text(encoding="utf-8")
        cleaned = _strip_forgejo_block(existing)
        if cleaned and not cleaned.endswith("\n"):
            cleaned += "\n"
        new_content = cleaned + block
        # The file's OWN mode, not a fixed 0644. Two of these targets —
        # streamlit and shiny — are rendered 0600 because they carry the
        # shared PostgreSQL password, and rewriting them at 0644 here would
        # silently widen that, together with the FORGEJO_PASSWORD this block
        # adds. The other five render at the 0644 default, so they are
        # unaffected.
        _atomic_write(env_path, new_content, mode=env_path.stat().st_mode & 0o777)
        appended.append(svc)
    return tuple(appended)
