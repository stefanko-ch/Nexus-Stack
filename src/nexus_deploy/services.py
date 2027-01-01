"""Per-service admin-setup hooks for the auto-configure phase.

Three hook families cover the supported services:

**REST first-init** (Portainer, n8n, Metabase, LakeFS, OpenMetadata):

  1. Waits for the service container to be HTTP-ready
  2. Optionally checks "already configured" (idempotent skip)
  3. POSTs the admin-init / first-setup payload
  4. Yellow-warns on failure, never aborts

**docker-exec CLI** (RedPanda, Superset):

  1. Waits for the service container to be HTTP-ready
  2. Runs an in-container CLI (``rpk`` for RedPanda, ``superset
     fab`` for Superset) via ``docker exec -i``, with passwords
     piped via stdin to keep them out of docker's argv on the
     remote host
  3. Idempotent re-runs: RedPanda POSTs to its Admin API and falls
     through to a PUT when that reports the user already exists;
     Superset falls back to ``fab reset-password`` if ``fab
     create-admin`` reports user-exists

**Python-side file mutation** (Filestash):

  1. Stage 1: rendered bash pulls the container's config.json via
     ``docker exec cat``, base64-encoded over the wire
  2. Python locally mutates the JSON (Pydantic-typed config →
     dict transformations: strip protocol from host, force_ssl=true,
     inject S3 backend connections + middleware)
  3. Stage 2: rendered bash pipes the new config via base64 →
     ``docker exec -i sh -c 'cat > …'`` → ``docker restart`` →
     wait for /healthz again
  This pattern uses TWO ssh round-trips (vs. one for the bash-render
  family). The win: JSON mutation is pure-Python testable, replacing
  a 100-line jq chain with a typed dict transform.

Additional hooks (Wikijs, Dify, Windmill, Garage, SFTPGo) live
alongside these in the same file using whichever family fits the
service.

Why one ssh round-trip with rendered bash (consistent with
:mod:`infisical` / :mod:`secret_sync` / :mod:`seeder` /
:mod:`compose_runner`): the curl loop is proven, one SSH connection
vs N, and the rendered script is testable as a string.

Eight rounds of hardening preserved (one regression test per round
in ``tests/unit/test_services.py``):

R1. Orchestrator script begins with ``set -u`` (unset-var detection)
    but **NOT** ``set -e`` — a failed hook MUST not abort the rest
    (see R6). Per-hook bodies stay safe via explicit branches +
    ``|| echo ""`` capture patterns; no ``set -e`` reliance inside
    hooks either. R3 below is the corollary on tmpfile cleanup.
R2. Per-spec healthcheck timeout (Metabase 120s, OpenMetadata 180s,
    LakeFS 60s, Portainer 5s, n8n 60s — NOT a global default).
R3. Per-hook tmpfile cleanup. LakeFS + OpenMetadata create mode-600
    `mktemp` curl-config files (R4 — auth via --config, NOT argv)
    and clean them up via per-hook ``trap ... RETURN`` + explicit
    ``rm -f`` after the curl call. No shared cross-hook tmpfiles
    or EXIT trap; each hook is self-contained. (Portainer + n8n +
    Metabase don't need a tmpfile — their POST endpoints are
    auth-free, only the body is sensitive, and that travels via
    --data-binary @- stdin.)
R4. JSON setup-body built via jq with secrets injected as env vars
    (``NEXUS_P=value jq -n 'env.NEXUS_P'``), NOT positional
    ``--arg`` values that would land in jq's argv (visible via
    ``ps``). The body is then fed to curl via stdin
    (``--data-binary @-``) so neither jq nor curl carry secrets in
    argv. Auth headers / basic-auth go via ``curl --config <tmpfile>``
    (mode 600, RETURN-trap cleanup) — never via ``-H`` / ``-u``
    argv either. Together: no fork visible via ``ps -ef`` carries
    a credential value.
R5. Idempotent skip when ``already_configured_substring`` appears in
    the pre-setup probe response (e.g. ``"setup_complete":true``).
R6. error_strategy=continue: a failed hook NEVER aborts the orchestrator;
    the next hook still runs (yellow-warn-and-continue).
R7. Hook execution order matches the caller-provided ``enabled_hooks``
    argument (NOT registry insertion order). Operators get the order
    they typed.
R8. RESULT-line-per-hook: ``RESULT hook=<name> status=<configured|
    already-configured|failed|skipped-not-ready>``. The orchestrator
    parses one line per hook, never grepping for emoji.
"""

from __future__ import annotations

import base64
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

from nexus_deploy import _remote
from nexus_deploy.config import DEFAULT_ADMIN_USERNAME, NexusConfig, service_host
from nexus_deploy.infisical import BootstrapEnv

_RESULT_LINE_RE = re.compile(
    r"^RESULT hook=(?P<name>[A-Za-z0-9_-]+) "
    r"status=(?P<status>configured|already-configured|failed|skipped-not-ready)$",
    re.MULTILINE,
)

# Same alphabet as the RESULT line's `name` group. Used to validate
# hook names from the caller-provided `enabled_hooks` list before
# interpolating into the rendered bash — prevents shell injection
# via $(), backticks, semicolons, etc. if a buggy or adversarial
# caller ever passes a name with shell metacharacters. In production
# `enabled_hooks` comes from the orchestrator's $ENABLED_SERVICES
# list (sourced from `tofu output -json` keys — all alphanumeric +
# dash), so this is defence in depth.
_VALID_HOOK_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# The Iceberg warehouse `render_lakekeeper_hook` creates, and the object-key
# subtree it owns. Both names are part of the contract with the seeded
# notebook: `examples/workspace-seeds/marimo/_nexus_iceberg.py` opens
# LAKEKEEPER_WAREHOUSE by name, so renaming either here without renaming it
# there leaves the notebook asking for a warehouse that does not exist.
# The prefix matters because the data bucket is shared -- Unity Catalog
# addresses it at the root and pg-ducklake writes tables into it.
LAKEKEEPER_WAREHOUSE = "nexus"
#: Hue's Django superuser. Not the shared `admin_username`: Hue keeps its
#: own Django user table, and this name is what Infisical lists.
HUE_ADMIN_USERNAME = "nexus-hue-admin"

LAKEKEEPER_KEY_PREFIX = "lakekeeper"

HookStatus = Literal["configured", "already-configured", "failed", "skipped-not-ready"]


@dataclass(frozen=True)
class HookResult:
    """Outcome of one admin-setup hook."""

    name: str
    status: HookStatus


@dataclass(frozen=True)
class SetupResult:
    """Aggregate of all hook outcomes for one orchestrator call."""

    hooks: tuple[HookResult, ...]

    @property
    def configured(self) -> int:
        return sum(1 for h in self.hooks if h.status == "configured")

    @property
    def already_configured(self) -> int:
        return sum(1 for h in self.hooks if h.status == "already-configured")

    @property
    def skipped_not_ready(self) -> int:
        return sum(1 for h in self.hooks if h.status == "skipped-not-ready")

    @property
    def failed(self) -> int:
        return sum(1 for h in self.hooks if h.status == "failed")

    @property
    def failed_hooks(self) -> tuple[str, ...]:
        """Names of the hooks that failed, in the order they ran.

        A bare ``failed=1`` forces whoever reads the phase log to
        reconstruct which of the enabled services it was — from a
        second log, or by re-running. The names are already here; the
        summary just never carried them.
        """
        return tuple(h.name for h in self.hooks if h.status == "failed")

    @property
    def skipped_not_ready_hooks(self) -> tuple[str, ...]:
        """Names of the hooks that timed out waiting for their service.

        Same argument as :attr:`failed_hooks`: this is a degraded
        outcome, and a count alone does not say which service never
        came up.
        """
        return tuple(h.name for h in self.hooks if h.status == "skipped-not-ready")

    @property
    def is_success(self) -> bool:
        """All hooks ended in a non-failed terminal state."""
        return self.failed == 0


# ---------------------------------------------------------------------------
# Per-hook bash renderers. Each takes NexusConfig and returns a bash
# fragment that, when executed server-side, emits exactly one
# `RESULT hook=<name> status=<...>` line.
# ---------------------------------------------------------------------------


def _render_wait_healthy(
    *,
    name: str,
    url: str,
    timeout_seconds: int,
    interval_seconds: int = 2,
    predicate: str = '[ "$STATUS" = "200" ]',
) -> str:
    """Render a polling-wait loop; sets ``$READY`` to ``true``/``false``.

    Bounded by **wall-clock** (``$SECONDS``), not iteration count.
    Earlier versions used ``for _ in $(seq 1 N)`` with N derived
    from ``timeout_seconds // interval_seconds``, but each iteration
    could spend up to curl's ``--max-time`` waiting for a stalled
    response PLUS ``sleep interval_seconds`` between probes — so a
    "60s" timeout could blow out to ~200s in the worst case while
    still printing the misleading "after 60s" warning. Using
    ``$SECONDS`` keeps the upper bound close to ``timeout_seconds``:
    the worst case is ~``timeout_seconds + curl_max_time +
    interval_seconds`` (the loop can enter at SECONDS=N-1, then
    spend one more probe + sleep before the while-check fires
    again). For the typical Portainer/n8n/Metabase configs that's
    ~+7s; not exact, but bounded and accurate enough for the
    "after Ns — skipping" warning.

    The predicate runs against ``$STATUS`` (HTTP code from curl
    ``-w '%{http_code}'``). Specs that need a body-substring check
    (OpenMetadata's ``grep 'version'``) build a custom inner block
    instead of using this helper.
    """
    return f"""
READY=false
SECONDS=0
while [ "$SECONDS" -lt {timeout_seconds} ]; do
    STATUS=$(curl -s -o /dev/null -w '%{{http_code}}' --connect-timeout 3 --max-time 5 {shlex.quote(url)} 2>/dev/null || echo "000")
    if {predicate}; then READY=true; break; fi
    sleep {interval_seconds}
done
if [ "$READY" != "true" ]; then
    echo "  ⚠ {name} not ready after {timeout_seconds}s — skipping setup" >&2
    echo "RESULT hook={name} status=skipped-not-ready"
    return 0 2>/dev/null || exit 0
fi
"""


def render_portainer_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Portainer first-init: ``POST /api/users/admin/init`` (no auth).

    Idempotent via a **pre-check**, the same shape as the n8n and
    Metabase hooks: ``GET /api/users/admin/check`` answers 204 when an
    administrator already exists and 404 when none does
    (``api/http/handler/users/admin_check.go``). A re-run therefore
    reports ``already-configured`` without attempting a second write.

    Both branches key on the **HTTP status code**, never on the prose
    in an error body. An earlier revision matched the response against
    ``already initialized`` and every re-run landed in ``failed``: that
    string is the name of Portainer's Go identifier
    (``errAdminAlreadyInitialized``), while the text it actually puts
    on the wire is ``An administrator user already exists``. Matching
    an identifier instead of the payload is silently wrong for as long
    as nobody re-runs the hook.

    The POST's status code is kept as a second signal — 409 is
    Portainer's conflict for an existing administrator — so the hook is
    still correct if an admin appears between the check and the write.

    Only the status code is logged on failure, never the response body:
    this endpoint is the one we POST credentials to, and an error
    payload is not a safe thing to echo into a public CI log.

    Both captures end ``|| true`` with a ``:-000`` default rather than
    the ``|| echo "000"`` used elsewhere in this module. curl already
    writes ``000`` through ``-w`` when it never gets a response *and*
    exits non-zero, so the fallback appends a second one and the
    capture becomes the six-character ``000000``. That is harmless
    where the value is only equality-tested against a success code,
    which is what the other call sites do — but this hook prints the
    code in its failure diagnostic and branches on it, so a malformed
    value would be both misleading and unmatched.

    Secrets reach jq via env vars (``NEXUS_U`` / ``NEXUS_P``) and are
    referenced in the filter as ``env.NEXUS_U`` / ``env.NEXUS_P`` —
    NEVER as positional ``--arg`` values, which would put them in
    jq's argv (visible via ``ps``). The body is then piped to curl
    via stdin (``--data-binary @-``) so neither jq nor curl carry
    secrets in argv (R4).
    """
    del env  # not used; signature uniform across hooks
    username = config.admin_username or DEFAULT_ADMIN_USERNAME
    password = config.portainer_admin_password or ""
    if not password:
        return 'echo "RESULT hook=portainer status=skipped-not-ready"\n'
    username_q = shlex.quote(username)
    password_q = shlex.quote(password)
    wait = _render_wait_healthy(
        name="portainer",
        url="http://localhost:9090/api/system/status",
        timeout_seconds=5,
        interval_seconds=1,
    )
    return f"""
portainer_hook() {{
    {wait}
    ADMIN_CHECK=$(curl -s -o /dev/null -w '%{{http_code}}' --max-time 10 \\
        'http://localhost:9090/api/users/admin/check' 2>/dev/null || true)
    ADMIN_CHECK=${{ADMIN_CHECK:-000}}
    if [ "$ADMIN_CHECK" = "204" ]; then
        echo "RESULT hook=portainer status=already-configured"
        return 0
    fi
    BODY=$(NEXUS_U={username_q} NEXUS_P={password_q} jq -n \\
        '{{Username: env.NEXUS_U, Password: env.NEXUS_P}}')
    INIT_CODE=$(printf '%s' "$BODY" | curl -s -o /dev/null -w '%{{http_code}}' \\
        -X POST 'http://localhost:9090/api/users/admin/init' \\
        --max-time 30 \\
        -H 'Content-Type: application/json' \\
        --data-binary @- 2>/dev/null || true)
    INIT_CODE=${{INIT_CODE:-000}}
    case "$INIT_CODE" in
        2??)
            echo "RESULT hook=portainer status=configured"
            ;;
        409)
            echo "RESULT hook=portainer status=already-configured"
            ;;
        *)
            echo "  ⚠ portainer admin init returned HTTP $INIT_CODE (admin/check=$ADMIN_CHECK)" >&2
            echo "RESULT hook=portainer status=failed"
            ;;
    esac
}}
portainer_hook
"""


def render_n8n_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """n8n owner-setup: ``POST /rest/owner/setup`` (no auth, idempotent via /rest/settings).

    Body built with secrets injected via env vars (``NEXUS_E`` /
    ``NEXUS_P``), referenced in jq's filter as ``env.NEXUS_E`` /
    ``env.NEXUS_P``. The body is then piped to curl via stdin
    (``--data-binary @-``). Neither jq nor curl carry the password
    in argv (R4).
    """
    email = env.admin_email or ""
    password = config.n8n_admin_password or ""
    if not password or not email:
        return 'echo "RESULT hook=n8n status=skipped-not-ready"\n'
    email_q = shlex.quote(email)
    password_q = shlex.quote(password)
    wait = _render_wait_healthy(
        name="n8n",
        url="http://localhost:5678/healthz",
        timeout_seconds=60,
    )
    return f"""
n8n_hook() {{
    {wait}
    SETTINGS=$(curl -s --max-time 10 'http://localhost:5678/rest/settings' 2>/dev/null || echo "{{}}")
    NEEDS_SETUP=$(printf '%s' "$SETTINGS" | jq -r '.data.userManagement.showSetupOnFirstLoad // true | if . then "true" else "false" end' 2>/dev/null || echo "true")
    if [ "$NEEDS_SETUP" = "false" ]; then
        echo "RESULT hook=n8n status=already-configured"
        return 0
    fi
    BODY=$(NEXUS_E={email_q} NEXUS_P={password_q} jq -n \\
        '{{email: env.NEXUS_E, firstName: "Admin", lastName: "User", password: env.NEXUS_P}}')
    RESP=$(printf '%s' "$BODY" | curl -s -X POST 'http://localhost:5678/rest/owner/setup' \\
        --max-time 30 \\
        -H 'Content-Type: application/json' \\
        --data-binary @- 2>/dev/null || echo "")
    if echo "$RESP" | grep -q '"id"'; then
        echo "RESULT hook=n8n status=configured"
    else
        echo "RESULT hook=n8n status=failed"
    fi
}}
n8n_hook
"""


def render_metabase_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Metabase first-setup: ``POST /api/setup`` with one-time setup token.

    ``has-user-setup`` tells whether the admin exists, not the token: the
    pinned release keeps answering with a token after the setup, and
    refuses it. A restored database is in that state on every spin-up.
    """
    email = env.admin_email or ""
    password = config.metabase_admin_password or ""
    if not password or not email:
        return 'echo "RESULT hook=metabase status=skipped-not-ready"\n'
    email_q = shlex.quote(email)
    password_q = shlex.quote(password)
    wait = _render_wait_healthy(
        name="metabase",
        url="http://localhost:3000/api/health",
        timeout_seconds=120,
    )
    return f"""
metabase_hook() {{
    {wait}
    PROPS=$(curl -s --max-time 10 'http://localhost:3000/api/session/properties' 2>/dev/null || echo "")
    if printf '%s' "$PROPS" | jq -e '."has-user-setup" == true' >/dev/null 2>&1; then
        echo "RESULT hook=metabase status=already-configured"
        return 0
    fi
    SETUP_TOKEN=$(printf '%s' "$PROPS" | jq -r '."setup-token" // empty' 2>/dev/null || echo "")
    if [ -z "$SETUP_TOKEN" ]; then
        echo "  ⚠ metabase has no admin yet and gave no setup token" >&2
        echo "RESULT hook=metabase status=failed"
        return 0
    fi
    BODY=$(NEXUS_TOKEN="$SETUP_TOKEN" NEXUS_E={email_q} NEXUS_P={password_q} jq -n \\
        '{{token: env.NEXUS_TOKEN, user: {{email: env.NEXUS_E, first_name: "Admin", last_name: "User", password: env.NEXUS_P}}, prefs: {{site_name: "Nexus Stack Analytics", allow_tracking: false}}}}')
    # The status code follows the body on a line of its own. The body holds a
    # session id on success, so only the code is ever printed.
    RESP=$(printf '%s' "$BODY" | curl -s -X POST 'http://localhost:3000/api/setup' \\
        --max-time 30 -w '\\n%{{http_code}}' \\
        -H 'Content-Type: application/json' \\
        --data-binary @- 2>/dev/null || true)
    if echo "$RESP" | grep -q '"id"'; then
        echo "RESULT hook=metabase status=configured"
    else
        CODE=$(printf '%s' "$RESP" | tail -n 1)
        case "$CODE" in
            000|"") echo "  ⚠ metabase setup got no HTTP answer" >&2 ;;
            *) echo "  ⚠ metabase setup returned HTTP $CODE without a session id" >&2 ;;
        esac
        echo "RESULT hook=metabase status=failed"
    fi
}}
metabase_hook
"""


def render_lakefs_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """LakeFS: ``POST /api/v1/setup_lakefs`` then ``POST /api/v1/repositories``.

    Two-step: setup admin user (no auth, idempotent via ``/api/v1/config``
    ``setup_complete`` flag) THEN create the default repo (basic-auth
    using the just-created credentials, idempotent via "already exists"
    response substring). Both reported as one ``RESULT`` line; the
    repo step's status is folded into the overall hook outcome.
    """
    del env  # not used; signature uniform across hooks
    access_key = config.lakefs_admin_access_key or ""
    secret_key = config.lakefs_admin_secret_key or ""
    if not access_key or not secret_key:
        return 'echo "RESULT hook=lakefs status=skipped-not-ready"\n'
    access_q = shlex.quote(access_key)
    secret_q = shlex.quote(secret_key)
    # Storage namespace selection: BOTH HETZNER_S3_SERVER AND
    # HETZNER_S3_BUCKET must be set. Bucket alone isn't enough because LakeFS
    # also needs the endpoint URL to read/write S3, and a partially
    # configured tofu state (bucket without server) would land us in
    # the s3:// branch with broken connectivity. Both NexusConfig
    # fields are shlex-quoted into the rendered bash as literals, NOT
    # read from a remote env var — keeps the renderer pure.
    hetzner_bucket = config.hetzner_s3_bucket_lakefs or ""
    hetzner_server = config.hetzner_s3_server or ""
    hetzner_bucket_q = shlex.quote(hetzner_bucket)
    hetzner_server_q = shlex.quote(hetzner_server)
    wait = _render_wait_healthy(
        name="lakefs",
        url="http://localhost:8000/api/v1/healthcheck",
        timeout_seconds=60,
    )
    return f"""
lakefs_hook() {{
    {wait}
    CFG=$(curl -s --max-time 10 'http://localhost:8000/api/v1/config' 2>/dev/null || echo "")
    SETUP_DONE=false
    if echo "$CFG" | grep -q '"setup_complete":true'; then
        SETUP_DONE=true
    fi
    if [ "$SETUP_DONE" = "false" ]; then
        SETUP_BODY=$(NEXUS_AK={access_q} NEXUS_SK={secret_q} jq -n \\
            '{{username: "nexus-lakefs", key: {{access_key_id: env.NEXUS_AK, secret_access_key: env.NEXUS_SK}}}}')
        SETUP_RESP=$(printf '%s' "$SETUP_BODY" | curl -s -X POST 'http://localhost:8000/api/v1/setup_lakefs' \\
            --max-time 30 \\
            -H 'Content-Type: application/json' \\
            --data-binary @- 2>/dev/null || echo "")
        if ! echo "$SETUP_RESP" | grep -q 'access_key_id'; then
            if ! echo "$SETUP_RESP" | grep -qi 'already'; then
                echo "RESULT hook=lakefs status=failed"
                return 0
            fi
        fi
    fi
    HETZNER_BUCKET={hetzner_bucket_q}
    HETZNER_SERVER={hetzner_server_q}
    # BOTH must be set to pick the s3:// namespace (bucket alone
    # without endpoint would break read/write).
    if [ -n "$HETZNER_BUCKET" ] && [ -n "$HETZNER_SERVER" ]; then
        STORAGE_NS="s3://${{HETZNER_BUCKET}}/lakefs/"
        REPO_NAME="hetzner-object-storage"
    else
        STORAGE_NS="local://data/lakefs/"
        REPO_NAME="local-storage"
    fi
    REPO_BODY=$(jq -n \\
        --arg name "$REPO_NAME" \\
        --arg ns "$STORAGE_NS" \\
        '{{name: $name, storage_namespace: $ns, default_branch: "main", sample_data: false}}')
    # R4: basic-auth via curl --config tmpfile, NOT -u user:secret
    # in argv. The tmpfile is mode 600 + cleaned up by a function-
    # scoped RETURN trap (fires when lakefs_hook returns) plus an
    # explicit `rm -f` after the curl call.
    LFS_CFG=$(mktemp)
    chmod 600 "$LFS_CFG"
    trap 'rm -f "$LFS_CFG"' RETURN
    printf 'user = "%s:%s"\\n' {access_q} {secret_q} > "$LFS_CFG"
    REPO_RESP=$(printf '%s' "$REPO_BODY" | curl -s -X POST 'http://localhost:8000/api/v1/repositories' \\
        --config "$LFS_CFG" \\
        --max-time 30 \\
        -H 'Content-Type: application/json' \\
        --data-binary @- 2>/dev/null || echo "")
    rm -f "$LFS_CFG"
    trap - RETURN
    if echo "$REPO_RESP" | grep -q '"id"'; then
        echo "RESULT hook=lakefs status=configured"
    elif echo "$REPO_RESP" | grep -q 'already exists'; then
        if [ "$SETUP_DONE" = "true" ]; then
            echo "RESULT hook=lakefs status=already-configured"
        else
            echo "RESULT hook=lakefs status=configured"
        fi
    else
        echo "RESULT hook=lakefs status=failed"
    fi
}}
lakefs_hook
"""


def render_openmetadata_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """OpenMetadata: 3-step (default-pwd login → change-password → verify).

    Login API takes base64-encoded passwords; changePassword takes
    plain text. The orchestrator detects "already configured" via
    the default-login failing with ``invalid|unauthorized``.
    """
    new_password = config.openmetadata_admin_password or ""
    email = env.admin_email or ""
    if not new_password or not email:
        return 'echo "RESULT hook=openmetadata status=skipped-not-ready"\n'
    new_pw_q = shlex.quote(new_password)
    email_q = shlex.quote(email)
    # OpenMetadata's wait check is a body-substring grep, not an HTTP
    # status check — we render a custom wait loop here instead of using
    # _render_wait_healthy.
    return f"""
openmetadata_hook() {{
    EMAIL={email_q}
    DOMAIN=$(printf '%s' "$EMAIL" | cut -d'@' -f2)
    # Wall-clock-bounded wait (matches _render_wait_healthy's pattern):
    # each iteration spends up to ~5s in curl + 3s sleep, so an
    # iteration-counted loop would blow well past 180s in the
    # worst case. ``$SECONDS`` caps the real wall-time at 180.
    READY=false
    SECONDS=0
    while [ "$SECONDS" -lt 180 ]; do
        if curl -s --connect-timeout 3 --max-time 5 'http://localhost:8585/api/v1/system/version' 2>/dev/null | grep -q 'version'; then
            READY=true; break
        fi
        sleep 3
    done
    if [ "$READY" != "true" ]; then
        echo "  ⚠ openmetadata not ready after 180s — skipping setup" >&2
        echo "RESULT hook=openmetadata status=skipped-not-ready"
        return 0
    fi
    DEFAULT_PW_B64=$(printf 'admin' | base64 | tr -d '\\n')
    # NEXUS_PW carries the base64 of "admin" (default OpenMetadata
    # password) — public knowledge, but keep it out of jq's argv
    # uniformly with the other hooks. NEXUS_E is the email address.
    LOGIN_BODY=$(NEXUS_E="admin@${{DOMAIN}}" NEXUS_PW="$DEFAULT_PW_B64" jq -n \\
        '{{email: env.NEXUS_E, password: env.NEXUS_PW}}')
    LOGIN_RESP=$(printf '%s' "$LOGIN_BODY" | curl -s -X POST 'http://localhost:8585/api/v1/users/login' \\
        --max-time 30 \\
        -H 'Content-Type: application/json' \\
        --data-binary @- 2>/dev/null || echo "")
    TOKEN=$(printf '%s' "$LOGIN_RESP" | jq -r '.accessToken // empty' 2>/dev/null)
    if [ -z "$TOKEN" ] || [ "$TOKEN" = "null" ]; then
        if echo "$LOGIN_RESP" | grep -qi 'invalid\\|unauthorized\\|credentials'; then
            echo "RESULT hook=openmetadata status=already-configured"
        else
            echo "RESULT hook=openmetadata status=failed"
        fi
        return 0
    fi
    PW_BODY=$(NEXUS_NEW={new_pw_q} jq -n \\
        '{{username: "admin", oldPassword: "admin", newPassword: env.NEXUS_NEW, confirmPassword: env.NEXUS_NEW, requestType: "SELF"}}')
    # R4: Bearer token via curl --config tmpfile, NOT -H argv. The
    # tmpfile is mode 600 + cleaned up by a function-scoped RETURN
    # trap (fires when openmetadata_hook returns) plus an explicit
    # `rm -f` after the curl call.
    OM_CFG=$(mktemp)
    chmod 600 "$OM_CFG"
    trap 'rm -f "$OM_CFG"' RETURN
    printf 'header = "Authorization: Bearer %s"\\n' "$TOKEN" > "$OM_CFG"
    printf '%s' "$PW_BODY" | curl -s -X PUT 'http://localhost:8585/api/v1/users/changePassword' \\
        --config "$OM_CFG" \\
        --max-time 30 \\
        -H 'Content-Type: application/json' \\
        --data-binary @- >/dev/null 2>&1 || true
    rm -f "$OM_CFG"
    trap - RETURN
    # base64 reads the new password from stdin (printf is a bash
    # builtin → no fork → no `ps` exposure for the printf).
    NEW_PW_B64=$(printf '%s' {new_pw_q} | base64 | tr -d '\\n')
    # NEXUS_PW carries the base64-of-new-password — even base64 of
    # the password is sensitive (trivially reversible), so we route
    # via env var to keep it out of jq's argv.
    VERIFY_BODY=$(NEXUS_E="admin@${{DOMAIN}}" NEXUS_PW="$NEW_PW_B64" jq -n \\
        '{{email: env.NEXUS_E, password: env.NEXUS_PW}}')
    VERIFY_RESP=$(printf '%s' "$VERIFY_BODY" | curl -s -X POST 'http://localhost:8585/api/v1/users/login' \\
        --max-time 30 \\
        -H 'Content-Type: application/json' \\
        --data-binary @- 2>/dev/null || echo "")
    if printf '%s' "$VERIFY_RESP" | jq -r '.accessToken // empty' 2>/dev/null | grep -q '.'; then
        echo "RESULT hook=openmetadata status=configured"
    else
        echo "RESULT hook=openmetadata status=failed"
    fi
}}
openmetadata_hook
"""


# ---------------------------------------------------------------------------
# docker-exec hooks: RedPanda, Superset.
#
# Different family from the 5 REST hooks above. Pattern:
#   1. Wait for HTTP healthcheck (mostly via ``docker exec curl`` from
#      inside the container, since some endpoints aren't exposed
#      externally).
#   2. Run an in-container CLI (``rpk`` / ``superset fab``) via
#      ``docker exec -i``, with passwords piped via stdin so they
#      never reach docker's argv on the remote host.
#   3. Idempotent re-runs handled per-hook (RedPanda: rpk's "user
#      exists" error is treated as already-configured; Superset:
#      fab create-admin → fab reset-password fallback).
#
# Why argv-vs-stdin matters for docker exec: passing a password via
# ``docker exec -e RPK_PASS='$pass'`` lands the env-var literal in
# docker's argv on the host. The strictly-more-correct path is
# ``printf '%s' "$pass" | docker exec -i <container> <cli-reading-stdin>``,
# which keeps the password on stdin from end to end — never in argv on
# the host, in docker exec's cmdline, or in the inner CLI's argv.
#
# Which stdin-reading CLI depends on the service, and the tool's own
# flags decide it rather than the pattern: RedPanda uses its Admin API
# through ``curl -d @-`` because ``rpk acl user create`` has no
# stdin flag (checked against the image, twice — see the hook). Hooks
# targeting CLIs without any stdin path (Superset's ``fab
# create-admin``) still pay the in-container argv cost, but the
# host-level surface is always clean.
# ---------------------------------------------------------------------------


def render_redpanda_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """RedPanda SASL: Admin API user + ``rpk cluster config set superusers``.

    Wait via ``docker exec redpanda curl -sf /v1/status/ready`` (the
    admin API isn't exposed outside the container; ``-sf`` requires
    a true 2xx status, not just a transport-level success). The password
    reaches the container on stdin and is read by
    ``curl --data-binary @-``, so it never lands in any process's argv
    on any of the three surfaces
    (host, docker exec, container). ``rpk`` is not used for the user
    because it has no stdin flag — see the comment at the call site.

    Idempotency contract — always converges to ``configured``
    (or ``failed`` / ``skipped-not-ready``); NO ``already-configured``
    path. Reasoning:
    - First run: create user → cluster config → restart → verify ✓
    - Re-run with same Infisical password: POST reports "already
      exists" → PUT updates it in place (no broker restart, since the
      SASL listener is already on; and no delete, so there is never a
      moment without a user) → verify ✓ — ends in ``configured``, not
      ``already-configured``, because we DID re-write state (the
      password was rotated to its current value, even if that
      happens to equal the previous value).
    - Re-run with rotated password: same path as above, password
      now genuinely differs → external clients pick up new credential
      via Infisical sync.

    Nothing is ever deleted. The PUT is gated on the first
    create-attempt returning "already exists", so a transient broker
    glitch on the first create returns ``failed`` without touching
    existing state — and there is no point at which the broker has no
    SASL user.

    Restart of the broker happens ONLY on first setup, and
    ``USER_EXISTED`` is established by asking the broker
    (``GET /v1/security/users``) rather than by reading the create's
    status code. That distinction is the whole point: ``POST`` answers
    200 both for a new user and for a re-create with an unchanged
    password, so inferring from it made every re-deploy look like a
    first install and restarted the broker each time — which this
    paragraph used to deny. Subsequent rotations genuinely don't need a
    restart, because the SASL listener config is a one-time broker-side
    setting and only the credentials change. Restart failure is
    surfaced as ``failed`` (legacy ``|| true`` hid this — listener
    not picking up the SASL change is broken-but-silent).
    """
    del env  # not used; signature uniform across hooks
    password = config.redpanda_admin_password or ""
    if not password:
        return 'echo "RESULT hook=redpanda status=skipped-not-ready"\n'
    password_q = shlex.quote(password)
    return f"""
redpanda_hook() {{
    # Wall-clock-bounded readiness wait (matches the per-spec
    # healthcheck-timeout convention from R2).
    # `curl -sf` returns non-zero on 4xx/5xx responses (NOT just on
    # transport failures), so the loop only breaks on a true 200 OK
    # — earlier `curl -s` would have broken on a 503 too, letting the
    # SASL setup run while RedPanda was still "not ready".
    READY=false
    SECONDS=0
    while [ "$SECONDS" -lt 60 ]; do
        if docker exec redpanda curl -sf --connect-timeout 2 --max-time 5 'http://localhost:9644/v1/status/ready' >/dev/null 2>&1; then
            READY=true; break
        fi
        sleep 2
    done
    if [ "$READY" != "true" ]; then
        echo "  ⚠ redpanda admin API not ready after 60s — skipping SASL setup" >&2
        echo "RESULT hook=redpanda status=skipped-not-ready"
        return 0
    fi
    # Try create-first. Three outcomes:
    #   1. SUCCESS → fresh install, USER_EXISTED stays false (→ restart needed below)
    #   2. "already exists" → rotation case: PUT the current Infisical
    #      password over the existing user. Nothing is deleted, so the
    #      broker never sits without a SASL user; see the measured
    #      status codes below.
    #   3. Other error → bail with failed.
    # Pipe the password via stdin so it never lands in argv on ANY of
    # the three process-list surfaces:
    #   (1) host's `ps aux` — `printf '%s' "$VAR" | docker exec -i ...`
    #       uses shell-builtin printf (no argv) and the docker exec
    #       cmdline carries only flags and the curl invocation.
    #   (2) docker daemon's `ps aux` — same docker-exec cmdline.
    #   (3) inside the container — curl reads the body from stdin with
    #       `--data-binary @-` and never reflects it into its own argv.
    # The Admin API, not `rpk acl user create`. rpk has no
    # `--password-stdin` flag -- measured against the image this stack
    # actually runs:
    #
    #   $ docker run --rm --entrypoint rpk redpandadata/redpanda:v24.3.1 \
    #       acl user create --help
    #   --password string    New user's password
    #
    # A comment here previously claimed the flag was "confirmed
    # available on the pinned v24.3 image". It is not: the run of
    # 2026-09-06 failed with `unknown flag: --password-stdin`, leaving
    # the broker without its SASL user while the workflow stayed green.
    # The same flag had already been reverted once, in 7c3c530.
    #
    # `--password <value>` would work but puts the secret into rpk's
    # argv inside the container. The Admin API keeps it off every
    # process list: the JSON reaches `docker exec -i` on stdin and curl
    # reads it with `--data-binary @-`, so it is in no argv on the host,
    # in docker's, or in the container.
    #
    # Both writes are bounded. `SSHClient.run_script` has no default
    # timeout, so a broker that accepts the connection and then stops
    # answering would hang the deploy with no upper limit. 3s/30s rather
    # than the 2s/5s the readiness poll above uses: that one is a fast
    # liveness probe run in a loop, these are single writes that may wait
    # on a raft commit.
    #
    # Semantics, measured against a live v24.3.1 broker. The middle row
    # is the one that matters and the one an earlier version of this
    # comment omitted:
    #
    #   POST /v1/security/users        user absent               -> 200
    #                                  present, same password    -> 200
    #                                  present, changed password -> 500 "User already exists"
    #   PUT  /v1/security/users/<name> present                   -> 200 (password updated)
    #                                  absent                    -> 500 "User does not exist"
    #
    # Hence POST, then PUT on "already exists". That replaces the
    # previous delete-then-recreate rotation, which opened a window with
    # no SASL user at all -- the old comment called it "brief" and
    # accepted it; PUT removes it.
    REDPANDA_PASSWORD={password_q}
    RP_URL=http://localhost:9644/v1/security/users
    # Ask the broker, rather than inferring existence from the create's
    # status code. Because POST answers 200 both for a fresh user and for
    # an unchanged re-create, a re-deploy with the same Infisical password
    # is indistinguishable from a first install -- so USER_EXISTED stayed
    # false and the broker was restarted on EVERY spin-up, while the
    # docstring promised a restart only on first setup. Observed on
    # 2026-09-06: compose reported `Container redpanda Running` (untouched)
    # and the container's StartedAt still moved into the configure phase.
    #
    # `|| true` is right here: a broker that cannot answer this GET cannot
    # answer the write on the next line either, and that one reports
    # properly. A failed GET leaves the flag false, which costs an
    # unnecessary restart and nothing else.
    USER_EXISTED=false
    if docker exec redpanda curl -s --connect-timeout 3 --max-time 15 "$RP_URL" 2>/dev/null \
        | grep -q '"nexus-redpanda"'; then
        USER_EXISTED=true
    fi
    # jq builds the JSON, not printf: a password containing a quote,
    # a backslash or a newline would otherwise produce a malformed body
    # and a confusing 400. `random_password.redpanda_admin` sets
    # `special = false` today, so it cannot happen -- but that is a
    # coupling between a .tf file and this one with nothing enforcing
    # it, and jq is already used throughout this module.
    #
    # Password on stdin, not `jq --arg`: --arg would put it back into
    # jq's argv inside the container, undoing the point of the pipe.
    RP_BODY=$(printf '%s' "$REDPANDA_PASSWORD" \\
        | jq -Rsc '{{username:"nexus-redpanda",password:.,algorithm:"SCRAM-SHA-256"}}')
    # Clear the response file BEFORE each request, not only after reading
    # it. Consume-after-read closes the window only when the read is
    # actually reached: a deploy interrupted between the write and the read
    # leaves the body in place, and the next run's transport failure -- which
    # never touches the file, measured -- would then report it as its own.
    # With this, curl either writes a real response or the file is absent,
    # and the diagnostic says `(no body)`.
    #
    # `|| true` is right here and is not the swallowed-failure pattern:
    # `rm -f` succeeds on a missing file, so the only way this fails is an
    # unreachable container -- in which case the request on the next line
    # fails too and reports it properly. This command is not the failure
    # indicator for anything.
    # One path per invocation. Until #801 gave `spin-up.yml` a
    # `concurrency:` group, two runs really could reach this hook at the
    # same time; on a shared path each would clear and overwrite the other's response and
    # both diagnostics would be about the wrong request. `$$` is the PID of
    # the shell this script runs in, which differs per SSH session.
    RP_OUT=/tmp/rp-user.$$.out
    rp_clear_response() {{
        docker exec redpanda rm -f "$RP_OUT" >/dev/null 2>&1 || true
    }}
    rp_read_response() {{
        docker exec redpanda sh -c "cat $RP_OUT 2>/dev/null; rm -f $RP_OUT" 2>/dev/null || echo ""
    }}
    rp_clear_response
    CREATE_CODE=$(printf '%s' "$RP_BODY" | docker exec -i redpanda \\
        curl -s -o "$RP_OUT" -w '%{{http_code}}' \\
             --connect-timeout 3 --max-time 30 \\
             -X POST "$RP_URL" -H 'Content-Type: application/json' --data-binary @- 2>/dev/null || true)
    # `|| true` plus a default, NOT `|| echo "000"`. curl already writes
    # 000 to stdout when it cannot connect AND exits non-zero, so the
    # echo would append a second 000 and the diagnostic below would read
    # "HTTP 000000" -- contradicting the comment two lines down. CLAUDE.md
    # names this exact trap; the `|| echo "000"` form elsewhere in this
    # module is harmless only because those call sites compare against a
    # success code instead of printing it.
    CREATE_CODE=${{CREATE_CODE:-000}}
    # Consume the body: read it and delete it in the same exec. curl does
    # NOT truncate its `-o` file when it never reaches the server, so a
    # body left behind by the previous request would be reported as this
    # one's. Measured inside redpandadata/redpanda:v24.3.1 (curl 7.88.1):
    # a PUT to a closed port returns 000 and leaves the earlier
    # "User already exists" JSON in place. Without the delete, a broker
    # that died between the POST and the PUT would produce
    # `HTTP 000: {{"message":"User already exists"}}` -- an error message
    # naming a conflict that did not happen.
    CREATE_BODY=$(rp_read_response)
    if [ "$CREATE_CODE" != "200" ]; then
        # 000 means curl never spoke to the broker, so whatever is in
        # $CREATE_BODY cannot be this request's response. Only a real
        # HTTP status may be read as "the user is already there".
        if [ "$CREATE_CODE" != "000" ] && echo "$CREATE_BODY" | grep -qi 'already exists'; then
            USER_EXISTED=true
            rp_clear_response
            UPDATE_CODE=$(printf '%s' "$RP_BODY" | docker exec -i redpanda \\
                curl -s -o "$RP_OUT" -w '%{{http_code}}' \\
                     --connect-timeout 3 --max-time 30 \\
                     -X PUT "$RP_URL/nexus-redpanda" -H 'Content-Type: application/json' --data-binary @- 2>/dev/null || true)
            UPDATE_CODE=${{UPDATE_CODE:-000}}
            if [ "$UPDATE_CODE" != "200" ]; then
                # Same consume-and-delete as the create above.
                UPDATE_BODY=$(rp_read_response)
                # Mask the password before printing. The bodies observed
                # from this API carry only a message and a code, but an
                # error that echoed the request would put the secret in a
                # public build log, and that is not a risk worth taking
                # for a diagnostic. Bash parameter expansion, so the
                # value never reaches sed's argv either.
                UPDATE_BODY=${{UPDATE_BODY//"$REDPANDA_PASSWORD"/***}}
                echo "  ⚠ Admin API could not update the nexus-redpanda password (HTTP $UPDATE_CODE): ${{UPDATE_BODY:-(no body)}}" >&2
                echo "RESULT hook=redpanda status=failed"
                return 0
            fi
        else
            # 000 means curl never reached the endpoint, which is a
            # different fault from the API rejecting the request. Say
            # which rather than guessing.
            CREATE_BODY=${{CREATE_BODY//"$REDPANDA_PASSWORD"/***}}
            echo "  ⚠ Admin API could not create the nexus-redpanda user (HTTP $CREATE_CODE): ${{CREATE_BODY:-(no body)}}" >&2
            echo "RESULT hook=redpanda status=failed"
            return 0
        fi
    fi
    # rpk cluster config set: superusers list. Capture the result so
    # we can fail loudly — without this check, the user would have
    # no permissions and the broker would reject every ACL-protected
    # operation while the hook reported `configured`.
    SUPER_RESULT=$(docker exec redpanda rpk cluster config set superusers '["nexus-redpanda"]' 2>&1 || echo "")
    if ! echo "$SUPER_RESULT" | grep -qi 'success\\|updated\\|set'; then
        echo "  ⚠ rpk cluster config set superusers failed: $SUPER_RESULT" >&2
        echo "RESULT hook=redpanda status=failed"
        return 0
    fi
    # Restart only on FIRST setup. SASL listener config is set on the
    # broker side once and stays applied across rotations, so a
    # password-only change doesn't need a restart. An unconditional
    # restart would be harmless when the broker has no traffic but
    # introduces a multi-second window where producers/consumers
    # reconnect for no reason.
    if [ "$USER_EXISTED" = "false" ]; then
        # First-setup restart: the SASL listener config takes effect
        # only after a broker restart. Capture the exit code — if the
        # restart fails (network/disk/compose issue), the listener
        # never picks up the SASL change and external clients can't
        # authenticate, even though the user exists. Legacy `|| true`
        # would have hidden this.
        RESTART_RC=0
        if [ -f /opt/docker-server/stacks/redpanda/docker-compose.firewall.yml ]; then
            ( cd /opt/docker-server/stacks/redpanda && docker compose -f docker-compose.yml -f docker-compose.firewall.yml restart >/dev/null 2>&1 ) || RESTART_RC=$?
        else
            ( cd /opt/docker-server/stacks/redpanda && docker compose restart >/dev/null 2>&1 ) || RESTART_RC=$?
        fi
        if [ "$RESTART_RC" -ne 0 ]; then
            echo "  ⚠ docker compose restart redpanda failed (rc=$RESTART_RC) — SASL listener config not applied" >&2
            echo "RESULT hook=redpanda status=failed"
            return 0
        fi
        sleep 5
        # Wait for restart-readiness. `curl -sf` for proper status check.
        SECONDS=0
        while [ "$SECONDS" -lt 30 ]; do
            if docker exec redpanda curl -sf --connect-timeout 2 --max-time 5 'http://localhost:9644/v1/status/ready' >/dev/null 2>&1; then break; fi
            sleep 2
        done
    fi
    # Verify the user is in place after all state changes. `curl -sf`
    # → if the admin API is still not-ready, the verify probe fails
    # and we report `failed` (NOT a false-positive `configured`).
    USERS=$(docker exec redpanda curl -sf --max-time 10 'http://localhost:9644/v1/security/users' 2>/dev/null || echo "[]")
    if echo "$USERS" | grep -q 'nexus-redpanda'; then
        echo "RESULT hook=redpanda status=configured"
    else
        echo "RESULT hook=redpanda status=failed"
    fi
}}
redpanda_hook
"""


def render_superset_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Superset admin setup: ``superset fab create-admin`` (with reset-password fallback).

    Wait via ``/health`` substring grep ('OK'). Both ``fab create-admin``
    and ``fab reset-password`` accept ``--password "$VAR"`` — the
    password reaches the in-container shell via stdin, then is
    expanded as the inner argv (visible inside the container only,
    not via host ``ps``). Idempotent re-run: if create-admin reports
    user-exists, fall back to reset-password.
    """
    password = config.superset_admin_password or ""
    email = env.admin_email or ""
    if not password or not email:
        return 'echo "RESULT hook=superset status=skipped-not-ready"\n'
    password_q = shlex.quote(password)
    email_q = shlex.quote(email)
    return f"""
superset_hook() {{
    # Wall-clock-bounded readiness wait. Superset is slow on first
    # boot (db upgrade + init) — generous 5min timeout.
    READY=false
    SECONDS=0
    while [ "$SECONDS" -lt 300 ]; do
        if curl -s --connect-timeout 2 --max-time 5 'http://localhost:8089/health' 2>/dev/null | grep -q 'OK'; then
            READY=true; break
        fi
        sleep 5
    done
    if [ "$READY" != "true" ]; then
        echo "  ⚠ superset not ready after 5min — skipping admin setup" >&2
        echo "RESULT hook=superset status=skipped-not-ready"
        return 0
    fi
    # Pass password via stdin → in-container PASS var → fab argv. The
    # email is non-secret, so it goes via -e (host argv, but harmless).
    SUPERSET_PASSWORD={password_q}
    ADMIN_EMAIL={email_q}
    CREATE_RESULT=$(printf '%s' "$SUPERSET_PASSWORD" | \\
        docker exec -i -e ADMIN_EMAIL="$ADMIN_EMAIL" superset \\
        sh -c 'PASS=$(cat); superset fab create-admin --username admin --email "$ADMIN_EMAIL" --firstname Superset --lastname Admin --password "$PASS"' 2>&1 || echo "")
    if echo "$CREATE_RESULT" | grep -qi 'created\\|added'; then
        echo "RESULT hook=superset status=configured"
        return 0
    fi
    # Fallback: fab reset-password for the existing admin user.
    RESET_RESULT=$(printf '%s' "$SUPERSET_PASSWORD" | \\
        docker exec -i superset \\
        sh -c 'PASS=$(cat); superset fab reset-password --username admin --password "$PASS"' 2>&1 || echo "")
    if echo "$RESET_RESULT" | grep -qi 'reset\\|changed\\|success'; then
        echo "RESULT hook=superset status=already-configured"
    else
        echo "RESULT hook=superset status=failed"
    fi
}}
superset_hook
"""


def render_hedgedoc_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """HedgeDoc admin seed: ``node /hedgedoc/bin/manage_users --add EMAIL``.

    With CMD_ALLOW_EMAIL_REGISTER=false (the post-#618 default), no
    one can sign up through the web UI — the CLI is the only path
    to create the single admin account.

    Idempotent pattern mirrors Superset's: try ``--add`` first,
    if the user already exists fall back to ``--reset`` so a
    rotated random_password.hedgedoc_admin (or a re-seed after an
    R2 snapshot restore from a stack with a different password)
    converges the in-DB hash with the Infisical-stored secret.

    Secrets handling: the password is piped via stdin into ``docker
    exec -i`` and read by an in-container ``sh -c 'PASS=$(cat); ...'``
    wrapper, so the cleartext password reaches the ``node`` argv
    only INSIDE the container (visible to a hypothetical
    other-uid-attached process in that container, of which there is
    none) and NEVER appears in host-side ``ps`` output. Same threat
    model as Superset's hook.

    The /status endpoint returns 200 once the Node process bound
    its port; that's a sufficient readiness signal for the CLI
    sub-process to find a valid sequelize connection. We give the
    container 90s before bailing — first-init runs migrations, and
    the Postgres-DB-restore path adds another beat.
    """
    password = config.hedgedoc_admin_password or ""
    email = env.admin_email or ""
    if not password or not email:
        return 'echo "RESULT hook=hedgedoc status=skipped-not-ready"\n'
    password_q = shlex.quote(password)
    email_q = shlex.quote(email)
    wait = _render_wait_healthy(
        name="hedgedoc",
        url="http://localhost:3110/status",
        timeout_seconds=90,
    )
    return f"""
hedgedoc_hook() {{
    {wait}
    HEDGEDOC_ADMIN_EMAIL={email_q}
    HEDGEDOC_ADMIN_PASSWORD={password_q}
    # Try add first — stdin-pipe the password so the cleartext is
    # never in host argv. The inner sh reads stdin into PASS, then
    # invokes manage_users with --pass "$PASS" so the password is
    # in the CONTAINER's node argv only (host-side argv shows only
    # `sh -c '...'`). 2>&1 captures both manage_users's "already
    # exists" message (stdout) and any sequelize errors (stderr).
    CREATE_RESULT=$(printf '%s' "$HEDGEDOC_ADMIN_PASSWORD" | \\
        docker exec -i -e HEDGEDOC_ADMIN_EMAIL="$HEDGEDOC_ADMIN_EMAIL" hedgedoc \\
        sh -c 'PASS=$(cat); node /hedgedoc/bin/manage_users --add "$HEDGEDOC_ADMIN_EMAIL" --pass "$PASS"' 2>&1 || echo "")
    if echo "$CREATE_RESULT" | grep -q 'Created user'; then
        echo "RESULT hook=hedgedoc status=configured"
        return 0
    fi
    if ! echo "$CREATE_RESULT" | grep -q 'already exists'; then
        echo "  ⚠ hedgedoc admin create unexpected output: $CREATE_RESULT" >&2
        echo "RESULT hook=hedgedoc status=failed"
        return 0
    fi
    # Fallback: reset password so the in-DB hash matches the
    # Infisical-stored secret (re-converges after snapshot restore
    # with a rotated random_password, or operator-side `tofu taint`).
    RESET_RESULT=$(printf '%s' "$HEDGEDOC_ADMIN_PASSWORD" | \\
        docker exec -i -e HEDGEDOC_ADMIN_EMAIL="$HEDGEDOC_ADMIN_EMAIL" hedgedoc \\
        sh -c 'PASS=$(cat); node /hedgedoc/bin/manage_users --reset "$HEDGEDOC_ADMIN_EMAIL" --pass "$PASS"' 2>&1 || echo "")
    if echo "$RESET_RESULT" | grep -qi 'reset\\|changed\\|success'; then
        echo "RESULT hook=hedgedoc status=already-configured"
    else
        echo "  ⚠ hedgedoc admin reset unexpected output: $RESET_RESULT" >&2
        echo "RESULT hook=hedgedoc status=failed"
    fi
}}
hedgedoc_hook
"""


# ---------------------------------------------------------------------------
# Admin-setup hooks for the bash-render family: Uptime Kuma, Garage,
# Wiki.js, Dify, Windmill, SFTPGo. SFTPGo was originally a candidate
# for the filestash-style Python hook (two SSH round-trips), but its
# JSON construction is built remote-side via ``jq -n env``, so no
# Python-side mutation is needed and the bash-render pattern is
# uniform across all six.
# ---------------------------------------------------------------------------


# Runs inside the uptime-kuma container, which ships socket.io-client; Uptime
# Kuma has no other API for its first account or its monitors. Reads one JSON
# document from stdin and prints one word, plus the number of monitors added.
# No single quotes in here: it is passed as one single-quoted shell argument.
_UPTIME_KUMA_SETUP_JS = r"""
const { io } = require("socket.io-client");
const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
const done = (word, code) => { console.log(word); process.exit(code); };
setTimeout(() => done("timeout", 1), 90000);
const socket = io("http://localhost:3001", { reconnection: false });
const ask = (event, ...args) => new Promise((resolve) => socket.emit(event, ...args, resolve));
const monitors = new Promise((resolve) => socket.once("monitorList", resolve));
const answers = ({ host, port }) => new Promise((resolve) => {
  const probe = require("net").connect({ host, port, timeout: 3000 });
  const end = (result) => { probe.destroy(); resolve(result); };
  probe.on("connect", () => end(true)).on("timeout", () => end(false)).on("error", () => end(false));
});
socket.on("connect_error", () => done("unreachable", 1));
socket.on("connect", async () => {
  const fresh = await ask("needSetup");
  if (fresh) {
    const setup = await ask("setup", input.username, input.password);
    if (!setup.ok) done("setup-refused", 1);
  }
  const login = await ask("login", { username: input.username, password: input.password, token: "" });
  // Someone changed the password or switched two-factor login on. Theirs now.
  if (!login.ok) done(fresh ? "login-refused" : "foreign 0", fresh ? 1 : 0);
  const known = new Set(Object.values(await monitors).map((m) => m.name));
  const nameOf = (target) => target.host + ":" + target.port;
  const missing = input.targets.filter((target) => !known.has(nameOf(target)));
  const wanted = await Promise.all(missing.map((target) => !target.probe || answers(target)));
  let added = 0;
  for (const target of missing.filter((_, index) => wanted[index])) {
    const name = nameOf(target);
    const result = await ask("add", {
      type: "port", name, hostname: target.host, port: target.port,
      interval: 60, retryInterval: 60, maxretries: 2, resendInterval: 0, timeout: 48,
      accepted_statuscodes: ["200-299"], notificationIDList: {}, conditions: [],
      kafkaProducerBrokers: [], kafkaProducerSaslOptions: { mechanism: "None" }, rabbitmqNodes: [],
    });
    if (!result.ok) done("monitor-refused", 1);
    added += 1;
  }
  done((fresh ? "created " : "exists ") + added, 0);
});
"""


def render_uptime_kuma_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Uptime Kuma: create the admin account and one monitor per service port.

    Uptime Kuma 2 asks for a database on its first start and serves no
    Socket.io until it has one, which is why this setup used to fail (#145).
    ``UPTIME_KUMA_DB_TYPE`` in the compose file answers that question.

    The monitors are TCP checks on every port that a running container on
    ``app-network`` publishes, by container name. They need neither the Docker
    socket nor a way to the host. A monitor is known by its name, so a second
    run adds only what is missing.

    A stack that publishes nothing there, such as Postgres or Kafka, is
    checked on the ports its images declare. Images declare ports nobody uses,
    so of those only the ones that accept a connection now get a monitor.

    An account that no longer accepts the generated password is left alone and
    reported as ``already-configured``.

    Username, password and targets travel over stdin. Only the script's own
    words are printed, never an answer of the server.
    """
    del env  # signature uniform across hooks
    username = config.admin_username or DEFAULT_ADMIN_USERNAME
    password = config.kuma_admin_password or ""
    if not password:
        return 'echo "RESULT hook=uptime-kuma status=skipped-not-ready"\n'
    wait = _render_wait_healthy(
        name="uptime-kuma",
        url="http://localhost:3001/api/entry-page",
        timeout_seconds=120,
    )
    return f"""
uptime_kuma_hook() {{
    {wait}
    TARGETS=$(docker ps -q --filter network=app-network | xargs docker inspect 2>/dev/null | jq -c '
        [ .[] | (.Name | ltrimstr("/")) as $host
          | {{stack: (.Config.Labels["com.docker.compose.project"] // $host),
             ports: [ (.NetworkSettings.Ports // {{}}) | to_entries[] | select(.key | endswith("/tcp"))
                      | {{host: $host, port: (.key | split("/")[0] | tonumber),
                         published: ((.value // []) | length > 0)}} ]}} ]
        | group_by(.stack)
        | map([ .[].ports[] ] | any(.[]; .published) as $published
              | .[] | select(.published == $published)
              | {{host, port, probe: ($published | not)}})
        | sort_by(.host, .port)' 2>/dev/null)
    if [ -z "$TARGETS" ]; then
        echo "  ⚠ uptime-kuma: could not list the running services" >&2
        echo "RESULT hook=uptime-kuma status=failed"
        return 0
    fi
    ANSWER=$(NEXUS_U={shlex.quote(username)} NEXUS_P={shlex.quote(password)} NEXUS_T="$TARGETS" jq -n \\
            '{{username: env.NEXUS_U, password: env.NEXUS_P, targets: (env.NEXUS_T | fromjson)}}' \\
        | docker exec -i -w /app uptime-kuma node -e '{_UPTIME_KUMA_SETUP_JS}' 2>/dev/null)
    case "$ANSWER" in
        "created "*)
            echo "  ✓ uptime-kuma: admin account created, ${{ANSWER#* }} monitors added"
            echo "RESULT hook=uptime-kuma status=configured"
            ;;
        "exists "*)
            echo "  ✓ uptime-kuma: ${{ANSWER#* }} monitors added"
            echo "RESULT hook=uptime-kuma status=already-configured"
            ;;
        "foreign "*)
            echo "  ⚠ uptime-kuma: the admin login was changed — monitors not updated" >&2
            echo "RESULT hook=uptime-kuma status=already-configured"
            ;;
        *)
            echo "  ⚠ uptime-kuma setup failed: ${{ANSWER:-(no output)}}" >&2
            echo "RESULT hook=uptime-kuma status=failed"
            ;;
    esac
}}
uptime_kuma_hook
"""


def render_garage_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Garage: layout assign + apply + key create (one-time, idempotent).

    Three docker-exec calls on the ``garage`` container:
    1. ``/garage layout show`` — detect already-configured (legacy
       check ``"No nodes currently have"`` substring); skip with
       ``already-configured`` if configured.
    2. ``/garage node id`` — fetch node ID, validate as 64-hex,
       slice to first-16 short form (Garage's layout commands use
       the short form).
    3. ``/garage layout assign -z dc1 -c 100G $NODE_ID`` +
       ``/garage layout apply --version 1`` + ``/garage key create
       nexus-garage-key``.

    Wait via ``/health`` HTTP probe on the admin API (port 3903)
    bounded to 30s wall-clock.

    Idempotency contract:
    - Already-configured (any node has a role) → ``already-configured``
    - Layout missing nodes / new install → assign + apply + key →
      ``configured``
    - Node-id fetch fails / non-hex / wrong length → ``failed``
      (operator must investigate; auto-retry on next spin-up)
    """
    del config, env  # admin token comes via .env, not into the hook
    wait = _render_wait_healthy(
        name="garage",
        url="http://localhost:3903/health",
        timeout_seconds=30,
        interval_seconds=2,
    )
    return f"""
garage_hook() {{
{wait}
    # Capture the layout-show exit status separately. ``|| echo ""``
    # would silently treat ANY failure (Docker daemon unhealthy,
    # container missing, RPC timeout) as "already-configured"
    # because the grep then doesn't match. Surfacing the exit status
    # makes genuine container failures report `failed` instead of
    # false-positive `already-configured`.
    LAYOUT_RC=0
    LAYOUT_CHECK=$(docker exec garage /garage layout show 2>&1) || LAYOUT_RC=$?
    if [ "$LAYOUT_RC" -ne 0 ]; then
        echo "  ⚠ garage layout show failed (rc=$LAYOUT_RC) — container or daemon unhealthy" >&2
        echo "RESULT hook=garage status=failed"
        return 0
    fi
    if ! echo "$LAYOUT_CHECK" | grep -q "No nodes currently have"; then
        echo "RESULT hook=garage status=already-configured"
        return 0
    fi
    # Node id is the first line of `/garage node id`. Validate as
    # 64-char hex before using to avoid running layout commands
    # with garbage if Garage wasn't fully ready (the earlier wait
    # probe already gates this, but belt-and-braces).
    FULL_NODE_ID=$(docker exec garage /garage node id 2>&1 | head -1 || echo "")
    if [ -z "$FULL_NODE_ID" ] || [ ${{#FULL_NODE_ID}} -ne 64 ] \\
       || ! echo "$FULL_NODE_ID" | grep -qE '^[0-9a-fA-F]{{64}}$'; then
        echo "  ⚠ Garage node id missing or malformed — layout setup skipped" >&2
        echo "RESULT hook=garage status=failed"
        return 0
    fi
    NODE_ID="${{FULL_NODE_ID:0:16}}"
    if ! docker exec garage /garage layout assign -z dc1 -c 100G "$NODE_ID" >/dev/null 2>&1; then
        echo "RESULT hook=garage status=failed"
        return 0
    fi
    if ! docker exec garage /garage layout apply --version 1 >/dev/null 2>&1; then
        echo "RESULT hook=garage status=failed"
        return 0
    fi
    # `key create` is idempotent on the Garage side (returns the
    # existing key if it already exists), so we don't distinguish
    # already-exists from fresh-create. But we DO need to
    # distinguish 'idempotent no-op' from 'docker daemon unhealthy /
    # container missing' — the latter must surface as `failed`,
    # not silently report `configured`. Same class as the
    # layout-show R1 fix.
    KEY_RC=0
    docker exec garage /garage key create nexus-garage-key >/dev/null 2>&1 || KEY_RC=$?
    if [ "$KEY_RC" -ne 0 ]; then
        echo "  ⚠ garage key create failed (rc=$KEY_RC) — container or daemon unhealthy" >&2
        echo "RESULT hook=garage status=failed"
        return 0
    fi
    echo "RESULT hook=garage status=configured"
}}
garage_hook
"""


def render_wikijs_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Wiki.js: GraphQL ``setup`` mutation (creates admin + finalises install).

    Two-step:
    1. Wait for ``/healthz`` to return HTTP 200. Bounded to 90s.
       (Wiki.js returns plain ``OK`` only when status is 200, so a
       status-only check is equivalent to a body-grep.)
    2. POST GraphQL mutation ``setup($input: SetupInput!)`` with
       admin email + password (twice, "confirm" field) + site URL.
       Wiki.js returns ``{succeeded: true}`` on first run,
       ``{...message: "...already...}`` on re-run.

    Idempotency contract:
    - First run: setup succeeds → ``configured``
    - Re-run: response message contains "already" → ``already-configured``
    - Other: ``failed``

    Email source: ``env.forgejo_user_email`` if non-empty, else
    ``env.admin_email`` (single-address user identity for the Wiki).
    """
    password = config.wikijs_admin_password or ""
    email = env.forgejo_user_email or env.admin_email or ""
    domain = env.domain or ""
    if not password or not email or not domain:
        return 'echo "RESULT hook=wikijs status=skipped-not-ready"\n'
    password_q = shlex.quote(password)
    email_q = shlex.quote(email)
    site_url_q = shlex.quote(f"https://{service_host('wiki', domain, env.subdomain_separator)}")
    wait = _render_wait_healthy(
        name="wikijs",
        url="http://localhost:3005/healthz",
        timeout_seconds=90,
        interval_seconds=3,
        # Wiki.js's /healthz returns plain text "OK" with 200; a
        # STATUS check is sufficient (a body-grep for "ok" is the
        # same signal).
    )
    return f"""
wikijs_hook() {{
{wait}
    # Build the GraphQL setup mutation body via jq -n with env-var
    # inputs (NOT --arg, which would put values into jq's argv).
    SETUP_BODY=$(NEXUS_E={email_q} NEXUS_P={password_q} NEXUS_U={site_url_q} jq -n \\
        '{{query: "mutation ($input: SetupInput!) {{ setup(input: $input) {{ responseResult {{ succeeded message }} }} }}",
           variables: {{input: {{adminEmail: env.NEXUS_E, adminPassword: env.NEXUS_P, adminPasswordConfirm: env.NEXUS_P, siteUrl: env.NEXUS_U, telemetry: false}}}}}}')
    SETUP_RESP=$(printf '%s' "$SETUP_BODY" | curl -s -X POST 'http://localhost:3005/graphql' \\
        --max-time 30 \\
        -H 'Content-Type: application/json' \\
        --data-binary @- 2>/dev/null || echo "")
    if echo "$SETUP_RESP" | grep -q '"succeeded":true'; then
        echo "RESULT hook=wikijs status=configured"
    elif echo "$SETUP_RESP" | grep -qi 'already'; then
        echo "RESULT hook=wikijs status=already-configured"
    else
        echo "RESULT hook=wikijs status=failed"
    fi
}}
wikijs_hook
"""


def render_dify_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Dify: 2-step admin bootstrap (``/console/api/init`` → ``/console/api/setup``).

    Three stages:
    1. Wait for the API to return 200/302/307 on ``/`` (Dify's
       redirect-to-/install pattern indicates the API is alive).
       Bounded to 120s — Dify cold-starts slowly.
    2. Pre-check ``/console/api/setup`` GET — if step ``finished``,
       skip with ``already-configured``.
    3. POST ``/console/api/init`` with the init password (cookie-jar
       captures the session). Then POST ``/console/api/setup`` with
       admin email + name + password (using the cookie). Dify
       responds ``{result:"success"}`` on success.

    Idempotency contract:
    - ``/setup`` reports ``"step":"finished"`` → ``already-configured``
    - Init+setup both succeed → ``configured``
    - Init validation fails → ``failed`` (init password is the same
      as admin password — if init rejects it, setup will too)
    - Other → ``failed``

    Cookie-jar is a mode-600 tmpfile cleaned via RETURN trap.
    """
    password = config.dify_admin_password or ""
    email = env.admin_email or ""
    if not password or not email:
        return 'echo "RESULT hook=dify status=skipped-not-ready"\n'
    password_q = shlex.quote(password)
    email_q = shlex.quote(email)
    # Dify's wait predicate is "200 OR 302 OR 307" — uniform 200-only
    # check would skip-not-ready while Dify is doing its install
    # redirect dance. Render a custom wait loop instead of using
    # _render_wait_healthy.
    return f"""
dify_hook() {{
    # Two-stage readiness: wait for HTTP 200/302/307 on /.
    READY=false
    SECONDS=0
    while [ "$SECONDS" -lt 120 ]; do
        STATUS=$(curl -s -o /dev/null -w '%{{http_code}}' --connect-timeout 3 --max-time 5 'http://localhost:8501/' 2>/dev/null || echo "000")
        case "$STATUS" in
            200|302|307) READY=true; break ;;
        esac
        sleep 3
    done
    if [ "$READY" != "true" ]; then
        echo "  ⚠ dify not ready after 120s — skipping setup" >&2
        echo "RESULT hook=dify status=skipped-not-ready"
        return 0
    fi
    # Brief settling delay for Dify's API container — mirrors the
    # legacy 5s sleep after readiness probes returned.
    sleep 5
    SETUP_CHECK=$(curl -s --max-time 10 'http://localhost:8501/console/api/setup' 2>/dev/null || echo "")
    if echo "$SETUP_CHECK" | grep -q '"step":"finished"'; then
        echo "RESULT hook=dify status=already-configured"
        return 0
    fi
    # Cookie jar tmpfile — mode-600, cleaned on RETURN.
    DIFY_COOKIES=$(mktemp)
    chmod 600 "$DIFY_COOKIES"
    trap 'rm -f "$DIFY_COOKIES"' RETURN
    # Step 1: validate init password.
    INIT_BODY=$(NEXUS_P={password_q} jq -n '{{password: env.NEXUS_P}}')
    INIT_RESP=$(printf '%s' "$INIT_BODY" | curl -s -c "$DIFY_COOKIES" \\
        -X POST 'http://localhost:8501/console/api/init' \\
        --max-time 30 \\
        -H 'Content-Type: application/json' \\
        --data-binary @- 2>/dev/null || echo "")
    if ! echo "$INIT_RESP" | grep -q '"result":"success"'; then
        # Cleanup + trap reset on early-exit too — same set-u-leak
        # concern as the success-path cleanup below. R6 fixed only
        # the success path; R7 caught this matching failure path.
        rm -f "$DIFY_COOKIES"
        trap - RETURN
        echo "  ⚠ Dify init validation failed — configure manually at /install" >&2
        echo "RESULT hook=dify status=failed"
        return 0
    fi
    # Step 2: create admin account using the session cookie.
    SETUP_BODY=$(NEXUS_E={email_q} NEXUS_P={password_q} jq -n \\
        '{{email: env.NEXUS_E, name: "Admin", password: env.NEXUS_P}}')
    SETUP_RESP=$(printf '%s' "$SETUP_BODY" | curl -s -b "$DIFY_COOKIES" \\
        -X POST 'http://localhost:8501/console/api/setup' \\
        --max-time 30 \\
        -H 'Content-Type: application/json' \\
        --data-binary @- 2>/dev/null || echo "")
    # Explicit cleanup + trap reset before exit. The orchestrator
    # runs all hooks in one shell with `set -u`; a lingering RETURN
    # trap referencing $DIFY_COOKIES would fire on a later hook's
    # function-return and could trip set -u if the var is unset.
    # Same pattern as LakeFS / OpenMetadata.
    rm -f "$DIFY_COOKIES"
    trap - RETURN
    if echo "$SETUP_RESP" | grep -q '"result":"success"'; then
        echo "RESULT hook=dify status=configured"
    elif echo "$SETUP_RESP" | grep -qi 'already'; then
        echo "RESULT hook=dify status=already-configured"
    else
        echo "RESULT hook=dify status=failed"
    fi
}}
dify_hook
"""


def render_windmill_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Windmill: 5-stage bootstrap (readiness wait, admin user,
    optional regular user, workspace, secure default account).

    All API stages use ``WINDMILL_SUPERADMIN_SECRET`` as the Bearer
    token (NOT a session cookie — Windmill's superadmin secret
    authenticates the Admin API directly).

    Stages:
    1. Wait for ``/api/version`` to return 200 (Windmill is up).
    2. POST ``/users/create`` for ``$ADMIN_EMAIL`` with
       ``super_admin: true`` and ``$WINDMILL_ADMIN_PASS`` —
       gives operators the documented login.
    3. POST ``/users/create`` for ``$FORGEJO_USER_EMAIL`` (only if it
       differs from $ADMIN_EMAIL) with ``super_admin: false`` and
       the same password — non-admin user identity for workflow
       authorship.
    4. POST ``/workspaces/create`` with ``{id: "nexus", name: "Nexus
       Stack"}`` — creates the working namespace.
    5. POST ``/users/setpassword`` with a newly-generated random
       password to rotate the bootstrapped ``admin@windmill.dev``
       account away from ``$WINDMILL_SUPERADMIN_SECRET``. **Critical
       security step** — without this, anyone with the secret could
       log in as the default admin.

    Idempotency contract:
    - Step 2/3 see "already exists" → continue (legacy did the same)
    - Step 4 returns ``"nexus"`` body or "created" → configured;
      "already exists" → already-configured
    - Step 5 always re-rotates (cheap and ensures the default
      account stays sealed across re-runs)
    - Final hook status is driven by Step 4's outcome:
      - 200/201 / "nexus" body → ``configured``
      - 409 / "already exists" → ``already-configured``
      - else → ``failed``

    Bearer-token transport: ``WINDMILL_SUPERADMIN_SECRET`` is written
    to a mode-600 ``curl --config`` tmpfile (RETURN-trap cleanup) so
    it never reaches curl's argv via ``-H``. Same pattern as LakeFS /
    OpenMetadata.
    """
    superadmin_secret = config.windmill_superadmin_secret or ""
    admin_password = config.windmill_admin_password or ""
    admin_email = env.admin_email or ""
    if not superadmin_secret or not admin_password or not admin_email:
        return 'echo "RESULT hook=windmill status=skipped-not-ready"\n'
    secret_q = shlex.quote(superadmin_secret)
    pw_q = shlex.quote(admin_password)
    admin_q = shlex.quote(admin_email)
    user_email_q = shlex.quote(env.forgejo_user_email or "")
    wait = _render_wait_healthy(
        name="windmill",
        url="http://localhost:8200/api/version",
        timeout_seconds=120,
        interval_seconds=3,
    )
    return f"""
windmill_hook() {{
{wait}
    # Bearer-token tmpfile — mode-600, cleaned via RETURN trap.
    WM_CFG=$(mktemp)
    chmod 600 "$WM_CFG"
    trap 'rm -f "$WM_CFG"' RETURN
    NEXUS_S={secret_q} sh -c 'printf "header = \\"Authorization: Bearer %s\\"\\nheader = \\"Content-Type: application/json\\"\\n" "$NEXUS_S"' > "$WM_CFG"
    # Step 1: create the admin user (super_admin=true) for ADMIN_EMAIL.
    # NEXUS_E / NEXUS_P route email + password through env vars to jq —
    # NEVER `--arg`, which would land them in jq's argv.
    ADMIN_CREATE_BODY=$(NEXUS_E={admin_q} NEXUS_P={pw_q} jq -n \\
        '{{email: env.NEXUS_E, password: env.NEXUS_P, super_admin: true, name: "Admin"}}')
    printf '%s' "$ADMIN_CREATE_BODY" | curl -s --config "$WM_CFG" \\
        -X POST 'http://localhost:8200/api/users/create' \\
        --max-time 30 --data-binary @- >/dev/null 2>&1 || true
    # Step 2: optional regular user for FORGEJO_USER_EMAIL (if set and
    # differs from ADMIN_EMAIL). Single-address: USER_EMAIL may be a
    # comma-list, FORGEJO_USER_EMAIL is the single resolved address.
    FORGEJO_UE={user_email_q}
    if [ -n "$FORGEJO_UE" ] && [ "$FORGEJO_UE" != {admin_q} ]; then
        USER_CREATE_BODY=$(NEXUS_E="$FORGEJO_UE" NEXUS_P={pw_q} jq -n \\
            '{{email: env.NEXUS_E, password: env.NEXUS_P, super_admin: false, name: "User"}}')
        printf '%s' "$USER_CREATE_BODY" | curl -s --config "$WM_CFG" \\
            -X POST 'http://localhost:8200/api/users/create' \\
            --max-time 30 --data-binary @- >/dev/null 2>&1 || true
    fi
    # Step 3: create the `nexus` workspace. Capture HTTP body (rather
    # than just status code) because Windmill returns the workspace id
    # as a JSON-encoded string on success (e.g. \"nexus\").
    WS_BODY=$(jq -n '{{id: "nexus", name: "Nexus Stack"}}')
    WS_RESP=$(printf '%s' "$WS_BODY" | curl -s --config "$WM_CFG" \\
        -X POST 'http://localhost:8200/api/workspaces/create' \\
        --max-time 30 --data-binary @- 2>/dev/null || echo "")
    # Step 4 (always): rotate `admin@windmill.dev` away from
    # WINDMILL_SUPERADMIN_SECRET. Critical security step — without
    # this, anyone with the (long-lived) secret could log in as the
    # default admin. Generate a fresh random password every spin-up.
    # Capture the HTTP status — if the rotation fails (wrong secret,
    # API error), emit a stderr warning AND override the final hook
    # status to `failed`. Silencing this with `|| true` would have
    # left the default admin usable while the hook reported success.
    RANDOM_PW=$(openssl rand -base64 32)
    DEFPW_BODY=$(NEXUS_RP="$RANDOM_PW" jq -n '{{password: env.NEXUS_RP}}')
    DEFPW_STATUS=$(printf '%s' "$DEFPW_BODY" | curl -s --config "$WM_CFG" \\
        -o /dev/null -w '%{{http_code}}' \\
        -X POST 'http://localhost:8200/api/users/setpassword' \\
        --max-time 30 --data-binary @- 2>/dev/null || echo "000")
    unset RANDOM_PW
    # Explicit cleanup + trap reset. Orchestrator runs all hooks
    # in one shell with `set -u`; a lingering RETURN trap referencing
    # $WM_CFG would fire on a later hook's function-return and trip
    # set -u once the var is unset. Same pattern as LakeFS / OpenMetadata.
    rm -f "$WM_CFG"
    trap - RETURN
    # Final status combines workspace-create outcome AND the
    # security-critical default-admin rotation. Either failing →
    # hook reports failed.
    case "$DEFPW_STATUS" in
        200|204) ;;  # rotation succeeded
        *)
            echo "  ⚠ Windmill default-admin password rotation returned HTTP $DEFPW_STATUS — admin@windmill.dev may still be usable with the superadmin secret" >&2
            echo "RESULT hook=windmill status=failed"
            return 0
            ;;
    esac
    if [ "$WS_RESP" = '"nexus"' ] || echo "$WS_RESP" | grep -qi 'created'; then
        echo "RESULT hook=windmill status=configured"
    elif echo "$WS_RESP" | grep -qi 'already exists'; then
        echo "RESULT hook=windmill status=already-configured"
    else
        echo "  ⚠ Windmill workspace create response: ${{WS_RESP:-no response}}" >&2
        echo "RESULT hook=windmill status=failed"
    fi
}}
windmill_hook
"""


def render_sftpgo_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """SFTPGo: 6-stage admin bootstrap + R2 default-user creation.

    The biggest hook in the file (~250 LoC of rendered bash). Kept
    as a single rendered bash function rather than a Python hook
    because all the JSON construction happens remote-side via
    ``jq -n`` env-vars (no Python-side typed mutation needed, unlike
    Filestash). Single SSH round-trip.

    Stages:
    1. Two-stage readiness: ``/healthz`` 200 AND ``/api/v2/token``
       basic-auth login succeeds (admin SQLite row written). Bounded
       to 60 iterations of 2s = 120s. Without the second check we'd
       hit the token endpoint before admin-init finished writing.
    2. R2 credentials guard: SFTPGo runs but no default user is
       created if R2 creds are missing (operator must configure
       manually); reports ``skipped-not-ready`` with that detail.
    3. Mint admin JWT via ``/api/v2/token`` (basic-auth).
    4. Pre-create local FS scratch dirs inside the container
       (``/var/lib/sftpgo/users/nexus-default``,
       ``/var/lib/sftpgo/folders/cloudflare_r2``,
       ``/var/lib/sftpgo/folders/hetzner_s3``) with chown 1000:1000.
       Without this, first SFTP listing fails ``lstat: no such file``.
    5. POST ``/api/v2/folders`` for R2 (always) and Hetzner Object
       Storage (only if all 5 HZ_* fields present).
    6. POST ``/api/v2/users`` with the local-FS scratch home + the
       registered virtual folders attached.

    Idempotency contract (status mapping is driven by the FINAL
    user-POST HTTP code; folder POSTs run unconditionally before
    that and only emit a stderr warning on non-{201,409} responses):
    - User POST 201 → ``configured`` (fresh install, or wiped volume)
    - User POST 400 / 409 → ``already-configured`` (named-volume
      preserves the user row across in-place spin-ups)
    - User POST any other code → ``failed``
    - Healthz/token probe times out → ``skipped-not-ready``
    - R2 missing → ``skipped-not-ready`` (operator configures
      manually in admin UI)
    - JWT mint fails (admin login 401) → ``failed``

    Argv-safety: admin password / user password / R2-secret-key /
    Hetzner-secret-key all pass through base64 env-var → remote
    bash → ``printf builtin → base64 -d → env-var → jq -n env``.
    No secret bytes ever land in argv on the runner OR remote shell.
    """
    admin_password = config.sftpgo_admin_password or ""
    user_password = config.sftpgo_user_password or ""
    r2_bucket = config.r2_data_bucket or ""
    r2_endpoint = config.r2_data_endpoint or ""
    r2_access_key = config.r2_data_access_key or ""
    r2_secret_key = config.r2_data_secret_key or ""
    if not admin_password or not user_password:
        return 'echo "RESULT hook=sftpgo status=skipped-not-ready"\n'
    if not (r2_bucket and r2_endpoint and r2_access_key and r2_secret_key):
        # R2-missing case: log a stderr diagnostic so operators see
        # why no default user was created. SFTPGo admin still up via
        # SFTPGO_DEFAULT_ADMIN_* env vars; user-creation is the
        # part that needs R2 to map to a virtual folder.
        return (
            'echo "  ⚠ sftpgo: R2 datalake credentials missing — '
            'default user not created (configure manually in admin UI)" >&2\n'
            'echo "RESULT hook=sftpgo status=skipped-not-ready"\n'
        )
    # All four R2 fields populated → render the full bootstrap.
    # Hetzner is optional; rendered per-spin-up based on which fields
    # are populated. We embed *all* four base64'd values unconditionally
    # — the inner `[ -n ... ]` guards on the remote side decide whether
    # to actually call sftpgo_post_folder for the Hetzner backend.
    hz_bucket = config.hetzner_s3_bucket_general or ""
    hz_server = config.hetzner_s3_server or ""
    hz_region = config.hetzner_s3_region or ""
    hz_access_key = config.hetzner_s3_access_key or ""
    hz_secret_key = config.hetzner_s3_secret_key or ""
    return f"""
sftpgo_hook() {{
    # Two-stage readiness: /healthz must answer 200 (process is up,
    # HTTP server bound), THEN /api/v2/token basic-auth must succeed
    # (admin SQLite row written). Without the second check, we hit
    # /api/v2/token while admin-init is still in flight and get 401
    # → "admin login failed", and the run looks green.
    SFTPGO_ADMIN_B64=$(printf '%s' {shlex.quote(admin_password)} | base64 | tr -d '\\n')
    SFTPGO_USER_B64=$(printf '%s' {shlex.quote(user_password)} | base64 | tr -d '\\n')
    SFTPGO_R2_BUCKET_B64=$(printf '%s' {shlex.quote(r2_bucket)} | base64 | tr -d '\\n')
    SFTPGO_R2_ENDPOINT_B64=$(printf '%s' {shlex.quote(r2_endpoint)} | base64 | tr -d '\\n')
    SFTPGO_R2_AK_B64=$(printf '%s' {shlex.quote(r2_access_key)} | base64 | tr -d '\\n')
    SFTPGO_R2_SK_B64=$(printf '%s' {shlex.quote(r2_secret_key)} | base64 | tr -d '\\n')
    SFTPGO_HZ_BUCKET={shlex.quote(hz_bucket)}
    SFTPGO_HZ_SERVER={shlex.quote(hz_server)}
    SFTPGO_HZ_REGION={shlex.quote(hz_region)}
    SFTPGO_HZ_AK_B64=$(printf '%s' {shlex.quote(hz_access_key)} | base64 | tr -d '\\n')
    SFTPGO_HZ_SK_B64=$(printf '%s' {shlex.quote(hz_secret_key)} | base64 | tr -d '\\n')
    SFTPGO_HZ_BUCKET_B64=$(printf '%s' {shlex.quote(hz_bucket)} | base64 | tr -d '\\n')
    SFTPGO_HZ_ENDPOINT_B64=$(printf '%s' {shlex.quote(hz_server)} | base64 | tr -d '\\n')
    READY=false
    SECONDS=0
    while [ "$SECONDS" -lt 120 ]; do
        STATUS=$(curl -s -o /dev/null -w '%{{http_code}}' --connect-timeout 3 --max-time 5 'http://localhost:8090/healthz' 2>/dev/null || echo "000")
        if [ "$STATUS" = "200" ]; then
            # /healthz is up; now verify admin login (admin row exists in SQLite).
            ADMIN_PW=$(printf '%s' "$SFTPGO_ADMIN_B64" | base64 -d)
            CFG=$(mktemp); chmod 600 "$CFG"
            printf 'user = "nexus-sftpgo:%s"\\n' "$ADMIN_PW" > "$CFG"
            TOKEN_STATUS=$(curl -s -o /dev/null -w '%{{http_code}}' --config "$CFG" --connect-timeout 3 --max-time 5 'http://localhost:8090/api/v2/token' 2>/dev/null || echo "000")
            rm -f "$CFG"
            unset ADMIN_PW
            if [ "$TOKEN_STATUS" = "200" ]; then READY=true; break; fi
        fi
        sleep 2
    done
    if [ "$READY" != "true" ]; then
        echo "  ⚠ sftpgo not ready after 120s — skipping default-user creation" >&2
        echo "RESULT hook=sftpgo status=skipped-not-ready"
        return 0
    fi
    # Mint the admin JWT. Same argv-safety pattern as the readiness
    # probe (mode-600 curl --config tmpfile).
    ADMIN_PW=$(printf '%s' "$SFTPGO_ADMIN_B64" | base64 -d)
    LOGIN_CFG=$(mktemp); chmod 600 "$LOGIN_CFG"
    trap 'rm -f "$LOGIN_CFG"' RETURN
    printf 'user = "nexus-sftpgo:%s"\\n' "$ADMIN_PW" > "$LOGIN_CFG"
    TOKEN_RESP=$(curl -s --config "$LOGIN_CFG" --max-time 10 'http://localhost:8090/api/v2/token' 2>/dev/null || echo "")
    rm -f "$LOGIN_CFG"
    trap - RETURN
    unset ADMIN_PW
    SFTPGO_TOKEN=$(printf '%s' "$TOKEN_RESP" | jq -r '.access_token // empty' 2>/dev/null)
    if [ -z "$SFTPGO_TOKEN" ]; then
        echo "  ⚠ sftpgo admin login failed — default user not created" >&2
        echo "RESULT hook=sftpgo status=failed"
        return 0
    fi
    SFTPGO_TOKEN_B64=$(printf '%s' "$SFTPGO_TOKEN" | base64 | tr -d '\\n')
    unset SFTPGO_TOKEN
    # Pre-create the local-FS scratch dirs that home_dir + each
    # folder's mapped_path expect. Without these, the first SFTP
    # listing returns "Failed to get directory listing" with no hint
    # that the dirs are missing. uid 1000 is SFTPGo's runtime user.
    if ! docker exec --user 0 sftpgo sh -c \\
        'mkdir -p /var/lib/sftpgo/users/nexus-default /var/lib/sftpgo/folders/cloudflare_r2 /var/lib/sftpgo/folders/hetzner_s3 \\
         && chown -R 1000:1000 /var/lib/sftpgo/users /var/lib/sftpgo/folders' >/dev/null 2>&1; then
        echo "  ⚠ sftpgo dir-prep (mkdir/chown) failed — first login may report 'Failed to get directory listing'" >&2
    fi
    # Helper: POST a virtual folder. Returns the HTTP status code
    # via stdout (caller captures with $()). All secret values reach
    # the remote env via base64 → printf builtin → base64 -d → env
    # var. jq -n reads the env vars (NOT --arg argv).
    sftpgo_post_folder() {{
        local _name="$1" _bucket_b64="$2" _endpoint_b64="$3" _region="$4" _ak_b64="$5" _sk_b64="$6"
        TOKEN_LOCAL=$(printf '%s' "$SFTPGO_TOKEN_B64" | base64 -d)
        BUCKET_LOCAL=$(printf '%s' "$_bucket_b64" | base64 -d)
        ENDPOINT_LOCAL=$(printf '%s' "$_endpoint_b64" | base64 -d)
        AK_LOCAL=$(printf '%s' "$_ak_b64" | base64 -d)
        SK_LOCAL=$(printf '%s' "$_sk_b64" | base64 -d)
        FCFG=$(mktemp); chmod 600 "$FCFG"
        printf 'header = "Authorization: Bearer %s"\\nheader = "Content-Type: application/json"\\n' "$TOKEN_LOCAL" > "$FCFG"
        FOLDER_STATUS=$(NAME="$_name" BUCKET="$BUCKET_LOCAL" ENDPOINT="$ENDPOINT_LOCAL" REGION="$_region" AK="$AK_LOCAL" SK="$SK_LOCAL" jq -n \\
            '{{name: env.NAME,
              mapped_path: ("/var/lib/sftpgo/folders/" + env.NAME),
              filesystem: {{provider: 1, s3config: {{bucket: env.BUCKET, endpoint: env.ENDPOINT, region: env.REGION, access_key: env.AK, access_secret: {{payload: env.SK, status: "Plain"}}, key_prefix: "", force_path_style: true}}}}}}' \\
            | curl -s -o /dev/null -w '%{{http_code}}' \\
              -X POST 'http://localhost:8090/api/v2/folders' \\
              --config "$FCFG" \\
              --data-binary @- 2>/dev/null || echo "000")
        rm -f "$FCFG"
        unset TOKEN_LOCAL BUCKET_LOCAL ENDPOINT_LOCAL AK_LOCAL SK_LOCAL
        printf '%s' "$FOLDER_STATUS"
    }}
    # R2 folder is always registered (we already validated R2 creds above).
    R2_STATUS=$(sftpgo_post_folder \\
        "cloudflare_r2" "$SFTPGO_R2_BUCKET_B64" "$SFTPGO_R2_ENDPOINT_B64" "auto" "$SFTPGO_R2_AK_B64" "$SFTPGO_R2_SK_B64")
    case "$R2_STATUS" in
        201|409) ;;  # created or already-exists are both fine
        *) echo "  ⚠ sftpgo R2 folder POST returned HTTP $R2_STATUS" >&2 ;;
    esac
    # Hetzner folder is optional — only if all 5 HZ fields are present
    # (bucket + server + region + access_key + secret_key). We check
    # the base64'd-form lengths because that's what's available in
    # this scope; the access/secret base64 strings are non-empty iff
    # their plaintext is non-empty.
    VFOLDERS_JSON='[{{"name":"cloudflare_r2","virtual_path":"/cloudflare_r2","quota_size":-1,"quota_files":-1}}]'
    if [ -n "$SFTPGO_HZ_BUCKET" ] && [ -n "$SFTPGO_HZ_SERVER" ] && [ -n "$SFTPGO_HZ_REGION" ] \\
       && [ -n "$SFTPGO_HZ_AK_B64" ] && [ -n "$SFTPGO_HZ_SK_B64" ]; then
        HZ_STATUS=$(sftpgo_post_folder \\
            "hetzner_s3" "$SFTPGO_HZ_BUCKET_B64" "$SFTPGO_HZ_ENDPOINT_B64" "$SFTPGO_HZ_REGION" "$SFTPGO_HZ_AK_B64" "$SFTPGO_HZ_SK_B64")
        case "$HZ_STATUS" in
            201|409)
                VFOLDERS_JSON='[{{"name":"cloudflare_r2","virtual_path":"/cloudflare_r2","quota_size":-1,"quota_files":-1}},{{"name":"hetzner_s3","virtual_path":"/hetzner_s3","quota_size":-1,"quota_files":-1}}]'
                ;;
            *) echo "  ⚠ sftpgo Hetzner folder POST returned HTTP $HZ_STATUS" >&2 ;;
        esac
    fi
    # Helper: POST the user with home_dir + virtual folders.
    TOKEN_LOCAL=$(printf '%s' "$SFTPGO_TOKEN_B64" | base64 -d)
    USER_PW=$(printf '%s' "$SFTPGO_USER_B64" | base64 -d)
    UCFG=$(mktemp); chmod 600 "$UCFG"
    trap 'rm -f "$UCFG"' RETURN
    printf 'header = "Authorization: Bearer %s"\\nheader = "Content-Type: application/json"\\n' "$TOKEN_LOCAL" > "$UCFG"
    USER_STATUS=$(VFOLDERS="$VFOLDERS_JSON" PASSWORD="$USER_PW" jq -n \\
        '{{username: "nexus-default",
          password: env.PASSWORD,
          home_dir: "/var/lib/sftpgo/users/nexus-default",
          permissions: {{"/": ["*"], "/cloudflare_r2": ["*"], "/hetzner_s3": ["*"]}},
          status: 1,
          filesystem: {{provider: 0}},
          virtual_folders: (env.VFOLDERS | fromjson)}}' \\
        | curl -s -o /dev/null -w '%{{http_code}}' \\
          -X POST 'http://localhost:8090/api/v2/users' \\
          --config "$UCFG" \\
          --data-binary @- 2>/dev/null || echo "000")
    rm -f "$UCFG"
    trap - RETURN
    unset TOKEN_LOCAL USER_PW SFTPGO_TOKEN_B64 SFTPGO_ADMIN_B64 SFTPGO_USER_B64
    case "$USER_STATUS" in
        201)     echo "RESULT hook=sftpgo status=configured" ;;
        400|409) echo "RESULT hook=sftpgo status=already-configured" ;;
        *)       echo "  ⚠ sftpgo user POST returned HTTP $USER_STATUS — configure manually" >&2
                 echo "RESULT hook=sftpgo status=failed" ;;
    esac
}}
sftpgo_hook
"""


def render_pg_ducklake_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """pg-ducklake: re-apply ``00-ducklake-bootstrap.sql`` on every
    spin-up to handle credential rotation.

    The bootstrap SQL is written to ``stacks/pg-ducklake/init/`` by
    service-env (PR #527), and Postgres'
    docker-entrypoint-initdb.d only executes scripts on an EMPTY data
    dir — so on persistent-volume deploys (named volume preserved
    across spin-ups), the freshly-rotated credentials in the SQL
    never make it into the running Postgres without this re-apply.

    Two stages:
    1. Wait for ``pg_isready`` — 30s wall-clock bound (``$SECONDS``-gated
       loop, ``sleep 2`` per iteration, so up to ~15 probes plus the
       partial second the loop entered on).
    2. Exec ``psql -f /docker-entrypoint-initdb.d/00-ducklake-bootstrap.sql``
       inside the container. Idempotent — the SQL itself uses
       ``DO $$ ... drop_secret EXCEPTION WHEN OTHERS THEN NULL ... $$``
       so re-runs against an already-bootstrapped DB are safe.

    Idempotency contract:
    - pg_isready times out → ``skipped-not-ready``
    - psql exec succeeds → ``configured``
    - psql exec fails → ``failed`` (legacy bash treated this as a
      yellow warning ``may already be applied``; we surface as failed
      so the operator can inspect, since a real psql failure means
      either the SQL has a syntax error OR the credentials in the
      SQL file don't match what Postgres expects)
    """
    del config, env
    return """
pg_ducklake_hook() {
    READY=false
    SECONDS=0
    while [ "$SECONDS" -lt 30 ]; do
        if docker exec pg-ducklake pg_isready -U nexus-pgducklake -d ducklake \\
                >/dev/null 2>&1; then
            READY=true
            break
        fi
        sleep 2
    done
    if [ "$READY" != "true" ]; then
        echo "  ⚠ pg_ducklake not ready after 30s — skipping bootstrap re-apply" >&2
        echo "RESULT hook=pg-ducklake status=skipped-not-ready"
        return 0
    fi
    if docker exec pg-ducklake psql -U nexus-pgducklake -d ducklake \\
            -f /docker-entrypoint-initdb.d/00-ducklake-bootstrap.sql \\
            >/dev/null 2>&1; then
        echo "RESULT hook=pg-ducklake status=configured"
    else
        echo "  ⚠ pg_ducklake bootstrap SQL re-apply failed — re-run manually to see the actual psql error:" >&2
        echo "    ssh nexus 'docker exec pg-ducklake psql -U nexus-pgducklake -d ducklake -f /docker-entrypoint-initdb.d/00-ducklake-bootstrap.sql'" >&2
        echo "RESULT hook=pg-ducklake status=failed"
    fi
}
pg_ducklake_hook
"""


def render_postgrest_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """PostgREST: create ``web_anon``, the role for requests without a token.

    It may read what is in ``public`` and change nothing. Before #646 such a
    request ran as ``nexus-postgres``, the superuser of the shared database.

    A hook and not an init container, because of when it runs: the shared
    database is dropped and restored after compose-up, with ``--no-acl``, so
    rights granted earlier would be gone.

    The rights are given once per database, and a later run leaves them as the
    operator set them. The marker is a comment on the role with the OID of the
    database: a restore recreates the database under a new OID, and a dump
    contains no comments on roles. The rights themselves cannot be the marker,
    because an operator may revoke them all. Everything is one transaction,
    which gives up after 30s if someone else holds a lock on a table.

    ``NOTIFY pgrst`` makes a PostgREST that started before the restore read
    the restored tables.
    """
    del config, env
    return r"""
postgrest_hook() {
    READY=false
    SECONDS=0
    while [ "$SECONDS" -lt 60 ]; do
        if docker exec postgres pg_isready -U nexus-postgres -d postgres \
                >/dev/null 2>&1; then
            READY=true
            break
        fi
        sleep 2
    done
    if [ "$READY" != "true" ]; then
        echo "  ⚠ the shared postgres stack did not answer within 60s; PostgREST needs it" >&2
        echo "RESULT hook=postgrest status=skipped-not-ready"
        return 0
    fi
    if ! OUT=$(docker exec -i postgres psql -U nexus-postgres -d postgres \
            -X -q -v ON_ERROR_STOP=1 2>&1 <<'SQL'
BEGIN;
SET LOCAL lock_timeout = '30s';
SELECT NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'web_anon') AS no_role \gset
\if :no_role
CREATE ROLE web_anon NOLOGIN;
\endif
SELECT 'nexus-stack: initial rights given in database ' || oid AS marker
  FROM pg_database WHERE datname = current_database() \gset
SELECT shobj_description('web_anon'::regrole, 'pg_authid')
  IS DISTINCT FROM :'marker' AS first_time \gset
\if :first_time
GRANT USAGE ON SCHEMA public TO web_anon;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO web_anon;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO web_anon;
COMMENT ON ROLE web_anon IS :'marker';
\endif
NOTIFY pgrst, 'reload schema';
COMMIT;
\echo first_time=:first_time
SQL
    ); then
        echo "  ⚠ could not set up the web_anon role: ${OUT:-(no output)}" >&2
        echo "RESULT hook=postgrest status=failed"
        return 0
    fi
    case "$OUT" in
        *first_time=t*) echo "RESULT hook=postgrest status=configured" ;;
        *first_time=f*) echo "RESULT hook=postgrest status=already-configured" ;;
        *)
            echo "  ⚠ unexpected output while setting up web_anon: ${OUT:-(no output)}" >&2
            echo "RESULT hook=postgrest status=failed"
            ;;
    esac
}
postgrest_hook
"""


# ---------------------------------------------------------------------------
# Filestash (Python-side file mutation).
#
# Filestash stores its admin-side state in a JSON file inside the
# container at ``/app/data/state/config/config.json``. Three things
# need fixing post-startup:
# 1. ``general.host`` defaults to the public URL with ``https://``
#    prefix — but Filestash treats that as a literal protocol marker
#    and breaks signed URLs unless we strip the prefix.
# 2. ``general.force_ssl`` defaults to ``null``/``false`` — must be
#    ``true`` to honour the Cloudflare-Access-only access pattern.
# 3. S3 backends (R2 / Hetzner / external) need to be injected as
#    pre-configured connections so admins don't need to re-enter
#    credentials in Filestash's web UI on first login.
#
# The hook pulls the JSON, mutates with typed Python dict transforms,
# and pushes back. Two ssh round-trips, pure mutation logic, fully
# testable without any I/O.
# ---------------------------------------------------------------------------


_FILESTASH_CONFIG_PATH = "/app/data/state/config/config.json"

# Marker tokens emitted by the pull-stage script. Both are
# distinct prefixes so no JSON content can collide with them
# (JSON can't start with whitespace-followed-by-uppercase-RESULT).
_FILESTASH_PULL_OK = "RESULT_PULL_OK"
_FILESTASH_PULL_NOT_READY = "RESULT_PULL_NOT_READY"
_FILESTASH_PULL_NO_CONFIG = "RESULT_PULL_NO_CONFIG"


def _filestash_has_r2(config: NexusConfig) -> bool:
    """All four R2 fields populated."""
    return bool(
        config.r2_data_endpoint
        and config.r2_data_access_key
        and config.r2_data_secret_key
        and config.r2_data_bucket,
    )


def _filestash_has_hetzner(config: NexusConfig) -> bool:
    return bool(
        config.hetzner_s3_server
        and config.hetzner_s3_access_key
        and config.hetzner_s3_secret_key
        and config.hetzner_s3_bucket_general,
    )


def _filestash_has_external(config: NexusConfig) -> bool:
    return bool(
        config.external_s3_endpoint
        and config.external_s3_access_key
        and config.external_s3_secret_key
        and config.external_s3_bucket,
    )


def _filestash_s3_connections(config: NexusConfig) -> list[dict[str, str]]:
    """Build the ``connections`` array.

    Order: R2 → Hetzner → External. The first one becomes the
    primary backend (see :func:`_filestash_primary_backend`).
    """
    out: list[dict[str, str]] = []
    if _filestash_has_r2(config):
        out.append({"type": "s3", "label": "R2 Datalake"})
    if _filestash_has_hetzner(config):
        out.append({"type": "s3", "label": "Hetzner Storage"})
    if _filestash_has_external(config):
        out.append({"type": "s3", "label": config.external_s3_label or "External Storage"})
    return out


def _filestash_s3_params(config: NexusConfig) -> dict[str, dict[str, str]]:
    """Build the per-backend params map keyed by label.

    Endpoints are normalised: ``HETZNER_S3_SERVER`` is stored without
    a scheme but Filestash needs a full URL, so we prefix
    ``https://``. R2 + external endpoints already include scheme.
    """
    out: dict[str, dict[str, str]] = {}
    if _filestash_has_r2(config):
        out["R2 Datalake"] = {
            "type": "s3",
            "access_key_id": config.r2_data_access_key or "",
            "secret_access_key": config.r2_data_secret_key or "",
            "endpoint": config.r2_data_endpoint or "",
            "region": "auto",
            "path": f"/{config.r2_data_bucket}/",
        }
    if _filestash_has_hetzner(config):
        out["Hetzner Storage"] = {
            "type": "s3",
            "access_key_id": config.hetzner_s3_access_key or "",
            "secret_access_key": config.hetzner_s3_secret_key or "",
            "endpoint": f"https://{config.hetzner_s3_server}",
            "region": config.hetzner_s3_region or "",
            "path": f"/{config.hetzner_s3_bucket_general}/",
        }
    if _filestash_has_external(config):
        label = config.external_s3_label or "External Storage"
        out[label] = {
            "type": "s3",
            "access_key_id": config.external_s3_access_key or "",
            "secret_access_key": config.external_s3_secret_key or "",
            "endpoint": config.external_s3_endpoint or "",
            "region": config.external_s3_region or "auto",
            "path": f"/{config.external_s3_bucket}/",
        }
    return out


def _filestash_primary_backend(config: NexusConfig) -> str | None:
    """First populated backend label, or None if no S3 backend is set up."""
    if _filestash_has_r2(config):
        return "R2 Datalake"
    if _filestash_has_hetzner(config):
        return "Hetzner Storage"
    if _filestash_has_external(config):
        return config.external_s3_label or "External Storage"
    return None


def _filestash_mutate_config(
    existing: dict[str, Any],
    *,
    config: NexusConfig,
) -> dict[str, Any]:
    """Apply the three transforms to a parsed config.json dict.

    Returns a NEW dict (does not mutate ``existing``) so callers can
    snapshot pre/post for diffing. The all-or-nothing transform is
    stricter than an in-place sed/jq chain, which could leave
    half-written state on a partial failure.
    """
    out: dict[str, Any] = json.loads(json.dumps(existing))  # deep copy

    general = out.setdefault("general", {})
    if isinstance(general, dict):
        host = general.get("host")
        if isinstance(host, str) and host.startswith("https://"):
            general["host"] = host[len("https://") :]
        general["force_ssl"] = True

    primary = _filestash_primary_backend(config)
    if primary is not None:
        out["connections"] = _filestash_s3_connections(config)
        params = _filestash_s3_params(config)
        # Filestash wants the middleware param values as JSON STRINGS,
        # not nested objects. This is the source of one of the original
        # PR's bug-classes — a missing tojson would parse but break the
        # admin UI on render. Pin via test snapshots.
        middleware = out.setdefault("middleware", {})
        if isinstance(middleware, dict):
            middleware["identity_provider"] = {
                "type": "passthrough",
                "params": json.dumps({"strategy": "direct"}),
            }
            middleware["attribute_mapping"] = {
                "related_backend": primary,
                "params": json.dumps(params),
            }

    return out


def _render_filestash_pull_script() -> str:
    """Stage 1: wait for filestash → wait for config.json → pull as base64.

    Emits exactly one of three marker lines so the Python-side parser
    knows what happened:
    - ``RESULT_PULL_NOT_READY`` — service never came up in 45s
    - ``RESULT_PULL_NO_CONFIG`` — service up but config.json absent
    - ``RESULT_PULL_OK <base64>`` — config.json captured

    The base64-encoding step keeps any binary bytes / newlines /
    quotes in config.json from breaking the line-based wire format
    on stdout.
    """
    return f"""
set -u
READY=false
SECONDS=0
while [ "$SECONDS" -lt 45 ]; do
    if curl -sf --connect-timeout 2 --max-time 5 \\
        'http://localhost:8334/healthz' >/dev/null 2>&1; then
        READY=true; break
    fi
    sleep 3
done
if [ "$READY" != "true" ]; then
    echo "  ⚠ filestash not ready after 45s — skipping setup" >&2
    echo "{_FILESTASH_PULL_NOT_READY}"
    exit 0
fi

CONFIG_PRESENT=false
SECONDS=0
while [ "$SECONDS" -lt 30 ]; do
    if docker exec filestash test -f {shlex.quote(_FILESTASH_CONFIG_PATH)} \\
        >/dev/null 2>&1; then
        CONFIG_PRESENT=true; break
    fi
    sleep 3
done
if [ "$CONFIG_PRESENT" != "true" ]; then
    echo "  ⚠ filestash config.json absent after 30s — skipping" >&2
    echo "{_FILESTASH_PULL_NO_CONFIG}"
    exit 0
fi

# base64 with -w0 (no-wrap) isn't on macOS / Alpine; pipe through `tr` instead.
CONFIG_B64=$(docker exec filestash cat {shlex.quote(_FILESTASH_CONFIG_PATH)} \\
    2>/dev/null | base64 | tr -d '\\n' || echo "")
if [ -z "$CONFIG_B64" ]; then
    echo "  ⚠ filestash config.json empty / unreadable" >&2
    echo "{_FILESTASH_PULL_NO_CONFIG}"
    exit 0
fi
echo "{_FILESTASH_PULL_OK} $CONFIG_B64"
"""


def _render_filestash_push_script(*, new_config_b64: str) -> str:
    """Stage 2: push base64'd config → restart → wait for /healthz.

    R4 — keep the base64 (and therefore the encoded S3 secret material)
    OUT of argv on the remote host. We feed the base64 string into
    ``base64 -d`` via heredoc on stdin (``cat << 'NEXUS_FS_PUSH_EOF'
    | base64 -d | docker exec -i …``), NOT as a positional argument to
    ``printf``. Heredoc bodies are written to the child's stdin by the
    bash shell directly; no fork in the pipeline carries the secret in
    argv visible to ``ps -ef`` on the nexus host.

    The single-quoted heredoc delimiter (``'NEXUS_FS_PUSH_EOF'``)
    disables variable expansion inside, so any ``$``-shaped bytes that
    coincidentally appear in base64 are not interpreted. The base64
    alphabet is ``[A-Za-z0-9+/=]`` — no underscores, no E-O-F sequence
    on its own line is reachable from a continuous (newline-stripped)
    base64 string — but we still defensively assert the delimiter
    doesn't appear inside the payload as a defence-in-depth check.

    pipefail is ON: a failure anywhere in the pipeline (missing
    ``base64`` binary, corrupt input, ``docker exec -i`` rejecting
    stdin) propagates to the if-branch's exit status. Without it the
    pipeline's status is just the last command's, which would mask a
    silent empty-write into config.json.

    Emits ``RESULT hook=filestash status=configured`` on success or
    ``status=failed`` if either the write or the post-restart
    healthcheck fails.
    """
    # Defensive guard: base64 alphabet check. If a future caller
    # supplies non-base64 content we want to fail loudly here, not
    # ship a broken script that the operator has to debug remotely.
    if not re.fullmatch(r"[A-Za-z0-9+/=]+", new_config_b64):
        raise ValueError("new_config_b64 contains characters outside the base64 alphabet")
    # Defence in depth — unreachable as long as the base64 alphabet
    # check above stands (b64 alphabet excludes underscores, the
    # delimiter contains them). Kept as a tripwire for any future
    # widening of the accepted alphabet that would invalidate the
    # collision-impossibility argument.
    delimiter = "NEXUS_FS_PUSH_EOF"
    if delimiter in new_config_b64:  # pragma: no cover
        raise ValueError(f"heredoc delimiter {delimiter!r} appears inside the payload")

    return f"""
set -u
set -o pipefail  # ANY pipeline-stage failure → non-zero exit, NOT just the last
cat <<'{delimiter}' 2>/dev/null | base64 -d 2>/dev/null | \\
    docker exec -i filestash sh -c 'cat > {shlex.quote(_FILESTASH_CONFIG_PATH)}' \\
    2>/dev/null
{new_config_b64}
{delimiter}
WRITE_RC=$?
if [ "$WRITE_RC" -ne 0 ]; then
    echo "  ✗ filestash config write failed (rc=$WRITE_RC)" >&2
    echo "RESULT hook=filestash status=failed"
    exit 0
fi

if ! docker restart filestash >/dev/null 2>&1; then
    echo "  ✗ filestash restart failed" >&2
    echo "RESULT hook=filestash status=failed"
    exit 0
fi

# Wait for /healthz after restart. Bounded at 30s — restart is
# typically <10s on cax31; longer than that means something is wrong.
RESTARTED=false
SECONDS=0
while [ "$SECONDS" -lt 30 ]; do
    if curl -sf --connect-timeout 2 --max-time 5 \\
        'http://localhost:8334/healthz' >/dev/null 2>&1; then
        RESTARTED=true; break
    fi
    sleep 2
done
if [ "$RESTARTED" != "true" ]; then
    echo "  ✗ filestash not ready 30s after restart" >&2
    echo "RESULT hook=filestash status=failed"
    exit 0
fi
echo "RESULT hook=filestash status=configured"
"""


def _parse_filestash_pull_output(stdout: str) -> dict[str, Any] | None | Literal["not-ready"]:
    """Decode the pull-stage marker line into one of three states.

    Return value:
    - ``"not-ready"`` — readiness probe didn't pass in time, OR
      config.json is absent (treated identically as ``skipped-not-ready``).
    - ``None`` — pull marker line malformed (parse error, treat as failure).
    - ``dict`` — successfully decoded config.json content.
    """
    for line in stdout.splitlines():
        if line in (_FILESTASH_PULL_NOT_READY, _FILESTASH_PULL_NO_CONFIG):
            return "not-ready"
        if line.startswith(_FILESTASH_PULL_OK + " "):
            b64 = line[len(_FILESTASH_PULL_OK) + 1 :].strip()
            try:
                raw = base64.b64decode(b64, validate=True)
                parsed = json.loads(raw.decode("utf-8"))
            except (ValueError, json.JSONDecodeError):
                return None
            if not isinstance(parsed, dict):
                return None
            return parsed
    return None


_FILESTASH_MARKER_PREFIXES = (
    _FILESTASH_PULL_OK,
    _FILESTASH_PULL_NOT_READY,
    _FILESTASH_PULL_NO_CONFIG,
    "RESULT hook=filestash",
)


def _forward_non_marker_stderr(stdout: str) -> None:
    """Forward remote diagnostic lines (``  ⚠ …``, ``  ✗ …``) to local stderr.

    Mirrors the bash-hook orchestrator's pattern (Modul-1.2 Round-4):
    the rendered script writes warnings to its stderr, ``merge_stderr=True``
    folds them into stdout, we strip the wire-format marker lines and
    forward the rest so operators see WHY a setup failed instead of
    just ``status=failed``.
    """
    for line in stdout.splitlines():
        if any(line.startswith(p) for p in _FILESTASH_MARKER_PREFIXES):
            continue
        sys.stderr.write(line + "\n")


def configure_filestash(
    config: NexusConfig,
    *,
    script_runner: ScriptRunner | None = None,
) -> HookResult:
    """End-to-end Filestash admin setup.

    Two SSH round-trips, with Python-side JSON mutation between them.
    Failure at any stage maps to ``status=failed`` (NOT ``not-ready``)
    EXCEPT for the explicit "not ready" / "no config" markers from
    stage 1 which are pre-setup states, not failures.

    Remote diagnostic lines (``  ⚠ …``, ``  ✗ …``) from both stages
    are forwarded to local stderr so failures are debuggable from the
    deploy log, not just visible as ``status=failed``.

    ``script_runner`` defaults to :func:`_remote.ssh_run_script` so
    tests can substitute a mock; the production caller
    (``run_admin_setups``) passes the same callable through.
    """
    runner = script_runner or _remote.ssh_run_script

    # Stage 1: pull
    out1 = runner(_render_filestash_pull_script())
    _forward_non_marker_stderr(out1.stdout)
    pulled = _parse_filestash_pull_output(out1.stdout)
    if pulled == "not-ready":
        return HookResult(name="filestash", status="skipped-not-ready")
    if pulled is None:
        sys.stderr.write("  ✗ filestash pull stage produced no parseable result\n")
        return HookResult(name="filestash", status="failed")

    # Stage 2: mutate locally
    new_config = _filestash_mutate_config(pulled, config=config)
    new_b64 = base64.b64encode(json.dumps(new_config).encode("utf-8")).decode("ascii")

    # Stage 3: push + restart + wait
    out2 = runner(_render_filestash_push_script(new_config_b64=new_b64))
    _forward_non_marker_stderr(out2.stdout)
    if "RESULT hook=filestash status=configured" in out2.stdout:
        return HookResult(name="filestash", status="configured")
    return HookResult(name="filestash", status="failed")


# ScriptRunner forward reference for type hints above (defined in
# the orchestration section below; the runtime alias is set there).
ScriptRunner = Callable[[str], "subprocess.CompletedProcess[str]"]


# ---------------------------------------------------------------------------
# Hook registry — maps service name → renderer function. NOT the
# execution-order source of truth — render_remote_script iterates the
# caller-provided ``enabled_hooks`` list, so the operator (or the CLI
# parser) controls the order. The dict insertion order here is only a
# debugging convenience (``supported_hooks()`` returns it).
# ---------------------------------------------------------------------------

HookRenderer = Callable[[NexusConfig, BootstrapEnv], str]


def render_unity_catalog_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Unity Catalog: create the ``unity`` catalog Spark is configured to use.

    Without this the first query on a fresh deployment fails with
    ``404 CATALOG_NOT_FOUND — Catalog not found: unity``, and nothing before
    that point looks wrong: the container is healthy, the API answers, and
    ``spark-defaults.conf`` names a catalog that simply does not exist yet.

    Easy to miss during development, and it was: upstream's image ships a
    pre-populated H2 metastore carrying sample catalogs, so every probe against
    the stock image found one. Switching the metastore to PostgreSQL starts it
    empty, which is when the gap appeared.

    ``docker exec`` with the container's own ``wget``, not host ``curl`` like
    the REST hooks above: this API publishes no port. It reaches the outside
    world only through the tunnel-fronted UI, so ``localhost:8080`` on the host
    is nothing. There is no ``curl`` in the image either -- the runtime stage is
    bare Alpine plus a JRE -- but BusyBox ``wget`` takes ``--post-data`` and
    ``--header``, which is all this needs.

    Idempotent by asking first: a GET on the catalog returns non-zero when it is
    absent, and re-running a spin-up must not fail on a catalog that is already
    there.

    ``-T 10`` on every call, including the ones inside the readiness loop.
    BusyBox wget defaults to a 900-second network read timeout, so a server that
    accepts the connection and then stalls would hang this hook for a quarter of
    an hour per call -- and the loop's ``$SECONDS < 180`` bound would not save
    it, because the check only runs between iterations. Measured in the image
    against a non-routable address: without ``-T`` the call was still running
    when a 20s cutoff killed it; with ``-T 3`` it returned after 3s. Same reason
    ``_render_wait_healthy`` above passes curl a ``--max-time``.
    """
    del config, env  # signature uniform across hooks
    api = "http://localhost:8080/api/2.1/unity-catalog/catalogs"
    return f"""
unity_catalog_hook() {{
    READY=false
    SECONDS=0
    while [ "$SECONDS" -lt 180 ]; do
        if docker exec unity-catalog wget -T 10 -q -O /dev/null {shlex.quote(api)} 2>/dev/null; then
            READY=true; break
        fi
        sleep 3
    done
    if [ "$READY" != "true" ]; then
        echo "  ⚠ Unity Catalog not ready after 180s — skipping setup" >&2
        echo "RESULT hook=unity-catalog status=skipped-not-ready"
        return 0
    fi

    if docker exec unity-catalog wget -T 10 -q -O /dev/null {shlex.quote(api + "/unity")} 2>/dev/null; then
        echo "RESULT hook=unity-catalog status=already-configured"
        return 0
    fi

    if docker exec unity-catalog wget -T 10 -q -O /dev/null \
        --header='Content-Type: application/json' \
        --post-data='{{"name":"unity","comment":"Default catalog for Nexus Stack. Spark reaches it as unity.<schema>.<table>."}}' \
        {shlex.quote(api)} 2>/dev/null; then
        echo "RESULT hook=unity-catalog status=configured"
    elif docker exec unity-catalog wget -T 10 -q -O /dev/null {shlex.quote(api + "/unity")} 2>/dev/null; then
        # The POST failed but the catalog is there. Two deploys can reach this
        # hook at once -- spin-up.yml had no concurrency group before #801 --
        # and the loser of that race would otherwise report `failed` for a catalog that
        # exists. Re-asking is also the honest answer for any other POST failure
        # that left the catalog behind.
        echo "RESULT hook=unity-catalog status=already-configured"
    else
        echo "  ⚠ Could not create the 'unity' catalog — Spark queries will report CATALOG_NOT_FOUND" >&2
        echo "RESULT hook=unity-catalog status=failed"
    fi
}}
unity_catalog_hook
"""


def render_lakekeeper_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Lakekeeper: bootstrap the server, then create the ``nexus`` warehouse.

    A fresh Lakekeeper has neither. Without them, the first PyIceberg call
    fails while everything looks healthy -- the container is up, /health
    answers 200, and the catalogue simply has nothing in it.

    **Two steps, not one, and the order is not optional.** Creating a
    warehouse before the server is bootstrapped returns
    ``404 ProjectNotFound`` for the default project id, measured against a
    fresh database. Bootstrapping first turns ``bootstrapped: false`` into
    ``true`` in ``/management/v1/info`` and returns 204.

    A failed bootstrap is a warning, not a verdict. Re-POSTing it on a server
    that already has one returns ``400 CatalogAlreadyBootstrapped``, so a
    single unanswered ``/info`` call is enough to walk this hook into a POST
    that fails for a perfectly healthy stack. The warehouse check decides the
    outcome instead.

    Host ``curl`` against ``localhost:8195``, not ``docker exec`` like the
    Unity Catalog hook: Lakekeeper publishes a port, and the image is
    distroless -- there is no shell, no curl and no wget inside it to exec
    into.

    The storage profile is what makes the warehouse usable from a notebook:

    - ``flavor: s3-compat`` + ``path-style-access`` -- R2 is not AWS S3
    - ``sts-enabled: false`` -- R2 has no AWS STS endpoint
    - ``remote-signing-enabled: true`` -- Lakekeeper signs each request on
      the client's behalf

    Remote signing is not a preference. With it off *and* STS off, Lakekeeper
    vends the client no credentials at all and the first write dies with
    ``AWS Error ACCESS_DENIED``, measured. It is also why
    ``stacks/marimo/Dockerfile`` installs ``s3fs``: PyIceberg implements
    remote signing only in its fsspec FileIO.

    ``credential-type: access-key`` rather than Lakekeeper's own
    ``cloudflare-r2`` type, which additionally requires a ``token`` field --
    a Cloudflare API token this stack does not have and does not want to
    mint.

    ``key-prefix`` scopes the warehouse to a subtree. The data bucket is
    shared: Unity Catalog addresses it at the root (``s3://<bucket>``) and
    pg-ducklake uses it as a default table path, so an unprefixed warehouse
    would interleave Iceberg metadata with their objects.

    Idempotent by asking first. A second create returns
    ``400 CreateWarehouseStorageProfileOverlap`` rather than a conflict code,
    so the re-check after a failed POST matters more here than usual: that
    status alone cannot distinguish "someone else just created it" from a
    genuine rejection.

    Secrets reach jq through env vars (``NEXUS_AK`` / ``NEXUS_SK``) and are
    referenced as ``env.NEXUS_AK`` / ``env.NEXUS_SK``, never as ``--arg``
    values, and the body is piped to curl over stdin. Neither process carries
    the R2 secret in argv (R4).
    """
    del env  # signature uniform across hooks
    bucket = config.r2_data_bucket or ""
    endpoint = config.r2_data_endpoint or ""
    access_key = config.r2_data_access_key or ""
    secret_key = config.r2_data_secret_key or ""
    if not (bucket and endpoint and access_key and secret_key):
        # No object storage, no warehouse worth creating. The catalogue still
        # runs and its UI still works, so this is a skip rather than a
        # failure.
        return 'echo "RESULT hook=lakekeeper status=skipped-not-ready"\n'

    base = "http://localhost:8195"
    wait = _render_wait_healthy(
        name="lakekeeper",
        url=f"{base}/health",
        timeout_seconds=120,
        interval_seconds=3,
    )
    profile = shlex.quote(
        json.dumps(
            {
                "type": "s3",
                "bucket": bucket,
                "region": "auto",
                "endpoint": endpoint,
                "flavor": "s3-compat",
                "path-style-access": True,
                "sts-enabled": False,
                "remote-signing-enabled": True,
                # `path`, not the `auto` default, and this is what makes
                # remote signing actually work against R2.
                #
                # Lakekeeper checks that the URL it is asked to sign belongs
                # to the table. With `auto` it guesses the URL style, and for
                # R2 it guesses wrong: `<account>.r2.cloudflarestorage.com/
                # <bucket>/<key>` looks virtual-hosted, so it reads the
                # ACCOUNT ID as the bucket. The audit log then shows a
                # table-location of `s3://<account id>/<bucket>/...`, which
                # matches no warehouse, and every write dies with
                # `SignError: Failed to sign request 400`.
                #
                # Measured on a live deployment; the server's own warning is
                # a red herring worth knowing about, because it blames the
                # client: "This is a bug in the query engine. When using
                # PyIceberg, please update to versions > 0.9.1" -- said to a
                # PyIceberg 0.12.0 client.
                "remote-signing-url-style": "path",
                "key-prefix": LAKEKEEPER_KEY_PREFIX,
            },
        ),
    )
    return f"""
lakekeeper_hook() {{
    {wait}
    INFO=$(curl -s --max-time 10 {shlex.quote(base + "/management/v1/info")} 2>/dev/null || echo "{{}}")
    BOOTSTRAPPED=$(printf '%s' "$INFO" | jq -r '.bootstrapped // false | tostring' 2>/dev/null || echo "false")
    if [ "$BOOTSTRAPPED" != "true" ]; then
        BOOT_CODE=$(printf '%s' '{{"accept-terms-of-use":true}}' | curl -s -o /dev/null -w '%{{http_code}}' \\
            -X POST {shlex.quote(base + "/management/v1/bootstrap")} \\
            --max-time 30 -H 'Content-Type: application/json' --data-binary @- 2>/dev/null || true)
        BOOT_CODE=${{BOOT_CODE:-000}}
        case "$BOOT_CODE" in
            2??) ;;
            *)
                # Warn, then carry on to the warehouse check rather than
                # reporting failure here. A non-2xx is ambiguous: a server
                # that is already bootstrapped answers this POST with
                # `400 CatalogAlreadyBootstrapped` (measured), so a single
                # unanswered /management/v1/info -- which leaves BOOTSTRAPPED
                # at its "false" default -- would otherwise make this hook
                # report `failed` for a stack whose warehouse is right there.
                # The warehouse check below is ground truth; if the bootstrap
                # genuinely failed, the create returns 404 ProjectNotFound and
                # the failure is reported there, with this warning above it.
                echo "  ⚠ lakekeeper bootstrap returned HTTP $BOOT_CODE — continuing to the warehouse check" >&2
                ;;
        esac
    fi

    EXISTING=$(curl -s --max-time 10 {shlex.quote(base + "/management/v1/warehouse")} 2>/dev/null || echo '{{}}')
    WH_ID=$(printf '%s' "$EXISTING" | jq -r --arg n {shlex.quote(LAKEKEEPER_WAREHOUSE)} \\
        '[.warehouses[]? | select(.name == $n)][0]["warehouse-id"] // empty' 2>/dev/null || true)
    if [ -n "$WH_ID" ]; then
        # The warehouse is there, but a warehouse created before the
        # remote-signing url-style was pinned carries `auto`, and against R2
        # that setting makes every write fail. Repair it in place rather than
        # reporting `already-configured` over a warehouse that cannot be
        # written to. Recreating instead is not an option: it would discard
        # the namespaces and table pointers while the Parquet stays in R2.
        URL_STYLE=$(printf '%s' "$EXISTING" | jq -r --arg n {shlex.quote(LAKEKEEPER_WAREHOUSE)} \\
            '[.warehouses[]? | select(.name == $n)][0]["storage-profile"]["remote-signing-url-style"] // "unset"' \\
            2>/dev/null || echo "unset")
        if [ "$URL_STYLE" = "path" ]; then
            echo "RESULT hook=lakekeeper status=already-configured"
            return 0
        fi
        FIX=$(NEXUS_AK={shlex.quote(access_key)} NEXUS_SK={shlex.quote(secret_key)} jq -n \\
            --argjson profile {profile} \\
            '{{"storage-profile": $profile,
               "storage-credential": {{type: "s3", "credential-type": "access-key",
                                      "access-key-id": env.NEXUS_AK,
                                      "secret-access-key": env.NEXUS_SK}}}}')
        FIX_CODE=$(printf '%s' "$FIX" | curl -s -o /dev/null -w '%{{http_code}}' \\
            -X POST "{base}/management/v1/warehouse/$WH_ID/storage" \\
            --max-time 60 -H 'Content-Type: application/json' --data-binary @- 2>/dev/null || true)
        FIX_CODE=${{FIX_CODE:-000}}
        case "$FIX_CODE" in
            2??)
                echo "RESULT hook=lakekeeper status=configured"
                ;;
            *)
                echo "  ⚠ lakekeeper warehouse has remote-signing-url-style=$URL_STYLE and the repair returned HTTP $FIX_CODE — writes will fail with SignError 400" >&2
                echo "RESULT hook=lakekeeper status=failed"
                ;;
        esac
        return 0
    fi

    BODY=$(NEXUS_AK={shlex.quote(access_key)} NEXUS_SK={shlex.quote(secret_key)} jq -n \\
        --argjson profile {profile} \\
        --arg name {shlex.quote(LAKEKEEPER_WAREHOUSE)} \\
        '{{"warehouse-name": $name, "storage-profile": $profile,
           "storage-credential": {{type: "s3", "credential-type": "access-key",
                                  "access-key-id": env.NEXUS_AK,
                                  "secret-access-key": env.NEXUS_SK}}}}')
    CREATE_CODE=$(printf '%s' "$BODY" | curl -s -o /dev/null -w '%{{http_code}}' \\
        -X POST {shlex.quote(base + "/management/v1/warehouse")} \\
        --max-time 60 -H 'Content-Type: application/json' --data-binary @- 2>/dev/null || true)
    CREATE_CODE=${{CREATE_CODE:-000}}
    case "$CREATE_CODE" in
        2??)
            echo "RESULT hook=lakekeeper status=configured"
            ;;
        *)
            # Re-ask rather than trust the code. Two spin-ups can reach this
            # hook at once (spin-up.yml had no concurrency group before #801), and
            # the loser gets the same 400 as a genuinely bad profile.
            if curl -s --max-time 10 {shlex.quote(base + "/management/v1/warehouse")} 2>/dev/null \\
                | jq -e --arg n {shlex.quote(LAKEKEEPER_WAREHOUSE)} \\
                  '[.warehouses[]? | select(.name == $n)] | length > 0' >/dev/null 2>&1; then
                echo "RESULT hook=lakekeeper status=already-configured"
            else
                # The body is not echoed: it repeats the request, R2 secret
                # included, and this log is public.
                echo "  ⚠ lakekeeper warehouse creation returned HTTP $CREATE_CODE — Iceberg clients will find no warehouse" >&2
                echo "RESULT hook=lakekeeper status=failed"
            fi
            ;;
    esac
}}
lakekeeper_hook
"""


def render_neo4j_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Neo4j: replace the built-in ``neo4j`` user with ``nexus-neo4j``.

    The official image can only seed a user called ``neo4j`` (from
    ``NEO4J_AUTH``), which is exactly the guessable default the ``nexus-``
    naming rule exists to prevent. Community Edition cannot suspend a user
    (``SET STATUS`` is Enterprise-only) but it can create one and drop
    another, so this hook does that:

    1. Wait for the HTTP port. Neo4j logs ``Bolt enabled`` before
       ``Remote interface available``, so HTTP answering implies Bolt does.
    2. Sign in as ``nexus-neo4j``. Success means an earlier run already
       created it -- ``already-configured`` unless step 4 has work to do.
    3. Otherwise sign in as ``neo4j`` and create ``nexus-neo4j``. If that
       fails, ask step 2 again before reporting ``failed``: a concurrent
       deploy may have created ``nexus-neo4j`` and dropped ``neo4j`` in
       between (possible until #801 serialised spin-ups).
    4. Sign in as ``nexus-neo4j`` and ``DROP USER neo4j IF EXISTS``.

    Both accounts use the one generated password, ``NEXUS_NEO4J_PASSWORD``,
    read from the container's own environment rather than from this script.
    Nothing secret is rendered here and nothing secret reaches a ``docker
    exec`` argument list: the Cypher is built inside the container by the
    ``printf`` builtin and piped to ``cypher-shell``, which takes its
    credentials from ``NEO4J_USERNAME`` / ``NEO4J_PASSWORD``. Those two are set
    per command, not on the container -- the image turns any container-level
    ``NEO4J_*`` variable into a config setting and refuses to start on
    ``NEO4J_PASSWORD``.

    The password is embedded in a double-quoted Cypher string literal. That
    is safe only because ``random_password.neo4j_admin`` has
    ``special = false``; :func:`nexus_deploy.service_env._render_neo4j`
    refuses anything but ``[A-Za-z0-9]`` so the assumption is enforced
    rather than hoped for.

    The output of the create step is never printed: a Cypher error can quote
    the statement, and the statement holds the password. The sign-in and
    drop steps carry no secret, so their output is forwarded on failure.

    Verified against ``neo4j:2026.08.1-community``: fresh database ->
    ``configured``; second run -> ``already-configured``; a restart keeps
    ``neo4j`` dropped.
    """
    del config, env  # the password is read inside the container
    return """
neo4j_hook() {
    READY=false
    SECONDS=0
    while [ "$SECONDS" -lt 180 ]; do
        if docker exec neo4j wget -T 5 -q -O /dev/null http://localhost:7474/ 2>/dev/null; then
            READY=true; break
        fi
        sleep 3
    done
    if [ "$READY" != "true" ]; then
        echo "  ⚠ neo4j not ready after 180s — skipping admin setup" >&2
        echo "RESULT hook=neo4j status=skipped-not-ready"
        return 0
    fi

    NEO4J_STATUS=already-configured
    SIGNIN_FAILED=false
    SIGNIN_OUTPUT=$(docker exec neo4j sh -c \\
        'NEO4J_USERNAME=nexus-neo4j NEO4J_PASSWORD="$NEXUS_NEO4J_PASSWORD" cypher-shell -d system "SHOW CURRENT USER"' \\
        2>&1) || SIGNIN_FAILED=true

    if [ "$SIGNIN_FAILED" = "true" ]; then
        if docker exec -i neo4j sh >/dev/null 2>&1 <<'NEXUS_NEO4J_CREATE_EOF'
printf 'CREATE USER `nexus-neo4j` IF NOT EXISTS SET PLAINTEXT PASSWORD "%s" CHANGE NOT REQUIRED;\\n' "$NEXUS_NEO4J_PASSWORD" \\
    | NEO4J_USERNAME=neo4j NEO4J_PASSWORD="$NEXUS_NEO4J_PASSWORD" cypher-shell -d system
NEXUS_NEO4J_CREATE_EOF
        then
            NEO4J_STATUS=configured
        elif SIGNIN_OUTPUT=$(docker exec neo4j sh -c \\
                'NEO4J_USERNAME=nexus-neo4j NEO4J_PASSWORD="$NEXUS_NEO4J_PASSWORD" cypher-shell -d system "SHOW CURRENT USER"' \\
                2>&1); then
            # The create failed, but nexus-neo4j signs in now. Two deploys can
            # reach this hook at once -- spin-up.yml had no concurrency group
            # before #801 -- and the loser finds `neo4j` already dropped by the
            # winner. Asking again is also the honest answer to a first
            # sign-in that failed for a reason that has since passed.
            NEO4J_STATUS=already-configured
        else
            # Which of the sign-ins was refused, and why, cannot be told
            # apart from here: both could be a wrong password on a database
            # that outlived a credential change, or `neo4j` already dropped.
            echo "  ⚠ neo4j: could not sign in as nexus-neo4j, and could not create it as neo4j either" >&2
            echo "    nexus-neo4j sign-in said: ${SIGNIN_OUTPUT:-(no output)}" >&2
            echo "    See 'Troubleshooting' in docs/stacks/neo4j.md" >&2
            echo "RESULT hook=neo4j status=failed"
            return 0
        fi
    fi

    DROP_FAILED=false
    DROP_OUTPUT=$(docker exec neo4j sh -c \\
        'printf "DROP USER neo4j IF EXISTS;\\n" | NEO4J_USERNAME=nexus-neo4j NEO4J_PASSWORD="$NEXUS_NEO4J_PASSWORD" cypher-shell -d system' \\
        2>&1) || DROP_FAILED=true
    if [ "$DROP_FAILED" = "true" ]; then
        echo "  ⚠ neo4j: nexus-neo4j exists, but dropping the built-in neo4j user failed" >&2
        echo "    cypher-shell said: ${DROP_OUTPUT:-(no output)}" >&2
        echo "RESULT hook=neo4j status=failed"
        return 0
    fi
    echo "RESULT hook=neo4j status=$NEO4J_STATUS"
}
neo4j_hook
"""


KEYCLOAK_BOOTSTRAP_USERNAME = "nexus-bootstrap"
"""The throwaway admin Keycloak creates from ``KC_BOOTSTRAP_ADMIN_*``.

Pinned in ``stacks/keycloak/docker-compose.yml`` as a literal, and here, so the
hook and the container agree without a rendered value.
"""


def render_keycloak_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Keycloak: replace the temporary bootstrap admin with a permanent one.

    Keycloak creates its first admin from ``KC_BOOTSTRAP_ADMIN_*``, marks it
    temporary (user attribute ``is_temporary_admin``) and shows *"You are
    logged in as a temporary admin user"* until a permanent admin exists. The
    marking has a reason: those two values stay in the container environment
    for its whole lifetime. So the container gets a throwaway account,
    ``nexus-bootstrap``, and this hook hands over to the account Infisical
    lists:

    1. Sign in as ``nexus-bootstrap`` -- a fresh realm -- and install the
       permanent admin with ``keycloak_admin_password``: create it, or reset
       its password if an earlier run stopped half-way, grant the master
       realm's ``admin`` role, then prove it by signing in as it and making an
       admin-only request with its token. Any failure keeps
       ``nexus-bootstrap``, so a half-finished run never locks the realm.
    2. Delete ``nexus-bootstrap``.

    A run whose permanent admin can already administer the realm skips step
    1. "Can administer" is probed, not assumed: the password grant issues a
    token to any enabled account, so an admin created by an earlier run whose
    role grant failed signs in fine and then gets 403 on every admin request.
    Such a run takes step 1 again, through ``nexus-bootstrap``, which that
    earlier run deliberately kept.
    If that admin is itself still flagged temporary -- deployments from before
    this hook bootstrapped the permanent username directly -- the flag cannot
    simply be cleared: measured on 26.7.3, a ``PUT`` of the user without
    ``is_temporary_admin`` answers ``204`` and keeps the attribute. The hook
    then hands over the way Keycloak's own banner recommends: install
    ``nexus-bootstrap`` as that admin, sign in as it, delete the temporary
    account, install the permanent one again, and continue at step 2. The
    recreated account has a new user id, so anything attached to the old one
    (an OTP device, group memberships) does not carry over.

    Every intermediate state is one a later run recognises -- temporary admin
    plus bootstrap, bootstrap alone, permanent admin plus bootstrap -- so an
    interrupted run is finished by the next one. If neither account signs in,
    the permanent admin is asked once more before ``failed``: two spin-ups could
    run at once before #801, and the loser finds ``nexus-bootstrap`` already
    deleted by the winner.

    Transport follows R4 throughout. Form and JSON bodies are built by ``jq``
    from environment variables and piped to ``curl --data-binary @-``; the
    bearer token goes into a mode-600 ``curl --config`` file written by the
    ``printf`` builtin. No ``curl`` or ``jq`` argv carries a password or a
    token. The file is removed by the wrapper rather than a ``RETURN`` trap:
    the body calls nested helper functions while the file is in use.

    Only HTTP status codes and usernames are printed. Keycloak's error
    bodies can echo the request, and the create request holds the password.
    """
    del env  # not used; signature uniform across hooks
    username = config.admin_username or DEFAULT_ADMIN_USERNAME
    password = config.keycloak_admin_password or ""
    bootstrap_password = config.keycloak_bootstrap_password or ""
    if not password or not bootstrap_password:
        return 'echo "RESULT hook=keycloak status=skipped-not-ready"\n'
    admin_u_q = shlex.quote(username)
    admin_p_q = shlex.quote(password)
    boot_u_q = shlex.quote(KEYCLOAK_BOOTSTRAP_USERNAME)
    boot_p_q = shlex.quote(bootstrap_password)
    wait = _render_wait_healthy(
        name="keycloak",
        url="http://localhost:8106/realms/master",
        timeout_seconds=180,
        interval_seconds=3,
    )
    return f"""
kc_token() {{
    # -j, not -r: -r ends the output with a newline, and in a form body that
    # newline becomes part of the last value -- the password. Keycloak then
    # answers `invalid_grant` for credentials that are correct. A JSON body
    # tolerates the trailing newline; this one does not.
    NEXUS_KC_U="$1" NEXUS_KC_P="$2" jq -jn \\
        '"grant_type=password&client_id=admin-cli&username=\\(env.NEXUS_KC_U|@uri)&password=\\(env.NEXUS_KC_P|@uri)"' \\
      | curl -s --max-time 10 -X POST "$KC/realms/master/protocol/openid-connect/token" \\
          -H 'Content-Type: application/x-www-form-urlencoded' --data-binary @- 2>/dev/null \\
      | jq -r '.access_token // empty' 2>/dev/null
}}
kc_auth() {{
    printf 'header = "Authorization: Bearer %s"\\nheader = "Content-Type: application/json"\\n' "$1" > "$KC_CFG"
}}
kc_get() {{
    curl -s --max-time 10 --config "$KC_CFG" "$KC$1" 2>/dev/null || true
}}
kc_status() {{
    local code
    code=$(curl -s -o /dev/null -w '%{{http_code}}' --max-time 10 --config "$KC_CFG" "$KC$1" 2>/dev/null || true)
    printf '%s' "${{code:-000}}"
}}
kc_send() {{
    local code
    code=$(curl -s -o /dev/null -w '%{{http_code}}' --max-time 10 --config "$KC_CFG" \\
        -X "$1" "$KC$2" --data-binary @- 2>/dev/null || true)
    printf '%s' "${{code:-000}}"
}}
kc_delete() {{
    local code
    code=$(curl -s -o /dev/null -w '%{{http_code}}' --max-time 10 --config "$KC_CFG" \\
        -X DELETE "$KC$1" 2>/dev/null || true)
    printf '%s' "${{code:-000}}"
}}
# kc_user USERNAME -- prints that user's JSON, or nothing if there is none.
# Returns 1 when the lookup itself failed (not 200, or not a JSON array), so a
# caller never mistakes "could not tell" for "absent" or "not temporary".
kc_user() {{
    local resp code
    resp=$(curl -s --max-time 10 --config "$KC_CFG" -w '\\n%{{http_code}}' \\
        "$KC/admin/realms/master/users?exact=true&briefRepresentation=false&username=$(jq -rn --arg u "$1" '$u|@uri')" \\
        2>/dev/null || true)
    code=${{resp##*$'\\n'}}
    resp=${{resp%$'\\n'*}}
    [ "$code" = "200" ] || return 1
    printf '%s' "$resp" | jq -e 'type == "array"' >/dev/null 2>&1 || return 1
    printf '%s' "$resp" | jq -c '.[0] // empty'
}}
kc_fail() {{
    echo "  ⚠ keycloak: $1" >&2
    echo "RESULT hook=keycloak status=failed"
}}
# kc_install USER PASS NOTE -- needs an admin token in $KC_CFG. Creates USER as
# a permanent admin, or resets its password if it exists, then proves it: signs
# in as USER and makes an admin-only request. On success $KC_CFG holds USER's
# token, so the caller is acting as USER from then on. Prints nothing on
# success; on failure reports through kc_fail, with NOTE appended to say which
# account still works, and returns 1.
kc_install() {{
    local u="$1" pw="$2" note="$3" code id role t ujson
    code=$(NEXUS_KC_U="$u" NEXUS_KC_P="$pw" jq -n \\
        '{{username: env.NEXUS_KC_U, enabled: true,
          credentials: [{{type: "password", value: env.NEXUS_KC_P, temporary: false}}]}}' \\
        | kc_send POST /admin/realms/master/users)
    if ! ujson=$(kc_user "$u"); then
        kc_fail "could not look up $u$note"; return 1
    fi
    id=$(printf '%s' "$ujson" | jq -r '.id // empty' 2>/dev/null || true)
    if [ "$code" = "409" ] && [ -n "$id" ]; then
        code=$(NEXUS_KC_P="$pw" jq -n '{{type: "password", value: env.NEXUS_KC_P, temporary: false}}' \\
            | kc_send PUT "/admin/realms/master/users/$id/reset-password")
        [ "$code" = "204" ] && code=201
    fi
    if [ "$code" != "201" ] || [ -z "$id" ]; then
        kc_fail "creating $u returned HTTP $code$note"; return 1
    fi
    role=$(kc_get /admin/realms/master/roles/admin | jq -c 'select(.id and .name == "admin")' 2>/dev/null || true)
    if [ -z "$role" ]; then
        kc_fail "could not read the master realm's admin role$note"; return 1
    fi
    code=$(printf '[%s]' "$role" | kc_send POST "/admin/realms/master/users/$id/role-mappings/realm")
    if [ "$code" != "204" ]; then
        kc_fail "granting admin to $u returned HTTP $code$note"; return 1
    fi
    t=$(kc_token "$u" "$pw")
    if [ -z "$t" ]; then
        kc_fail "$u was set up but cannot sign in$note"; return 1
    fi
    kc_auth "$t"
    code=$(kc_status "/admin/realms/master/users?max=1")
    if [ "$code" != "200" ]; then
        kc_fail "$u signs in but its admin request returned HTTP $code$note"; return 1
    fi
    return 0
}}
# kc_admin_token USER PASS -- a token for USER only if it can administer the
# realm, else nothing. The password grant issues a token to any enabled user,
# admin or not, so a signed-in account is not yet a usable one: an earlier run
# that created the admin but failed to grant its role leaves exactly that. The
# probe sends such a run down the bootstrap path, which can finish the grant,
# instead of failing on the account's first 403 every time.
kc_admin_token() {{
    local t code
    t=$(kc_token "$1" "$2")
    [ -n "$t" ] || return 0
    kc_auth "$t"
    code=$(kc_status "/admin/realms/master/users?max=1")
    [ "$code" = "200" ] && printf '%s' "$t"
    return 0
}}
keycloak_hook_body() {{
    local ADMIN_U={admin_u_q} ADMIN_P={admin_p_q}
    local BOOT_U={boot_u_q} BOOT_P={boot_p_q}
    local STATUS=already-configured TOKEN CODE USER_JSON USER_ID

    TOKEN=$(kc_admin_token "$ADMIN_U" "$ADMIN_P")
    if [ -n "$TOKEN" ]; then
        kc_auth "$TOKEN"
        if ! USER_JSON=$(kc_user "$ADMIN_U"); then
            kc_fail "could not read $ADMIN_U to check whether it is still temporary"
            return 0
        fi
        if printf '%s' "$USER_JSON" | jq -e '.attributes.is_temporary_admin' >/dev/null 2>&1; then
            # Bootstrapped directly under this name, before this hook existed.
            # Keycloak will not clear the flag: a PUT without it answers 204
            # and keeps it. So hand over the way Keycloak recommends -- through
            # $BOOT_U, delete, recreate.
            USER_ID=$(printf '%s' "$USER_JSON" | jq -r '.id')
            kc_install "$BOOT_U" "$BOOT_P" " — the temporary $ADMIN_U is unchanged" || return 0
            CODE=$(kc_delete "/admin/realms/master/users/$USER_ID")
            if [ "$CODE" != "204" ]; then
                kc_fail "deleting the temporary $ADMIN_U returned HTTP $CODE — $BOOT_U kept"
                return 0
            fi
            kc_install "$ADMIN_U" "$ADMIN_P" " — $BOOT_U kept" || return 0
            STATUS=configured
        fi
    else
        TOKEN=$(kc_token "$BOOT_U" "$BOOT_P")
        if [ -n "$TOKEN" ]; then
            kc_auth "$TOKEN"
            kc_install "$ADMIN_U" "$ADMIN_P" " — $BOOT_U kept" || return 0
            STATUS=configured
        else
            # A concurrent deploy (possible before #801) may have finished the hand-over
            # between the two sign-ins; ask once more before failing.
            TOKEN=$(kc_admin_token "$ADMIN_U" "$ADMIN_P")
            if [ -z "$TOKEN" ]; then
                kc_fail "neither $ADMIN_U nor $BOOT_U can administer the master realm — see 'The admin account' in docs/stacks/keycloak.md"
                return 0
            fi
            kc_auth "$TOKEN"
        fi
    fi
    unset TOKEN

    # $KC_CFG now holds the permanent admin's token.
    if ! USER_JSON=$(kc_user "$BOOT_U"); then
        kc_fail "could not look up $BOOT_U to delete it"
        return 0
    fi
    USER_ID=$(printf '%s' "$USER_JSON" | jq -r '.id // empty' 2>/dev/null || true)
    if [ -n "$USER_ID" ]; then
        CODE=$(kc_delete "/admin/realms/master/users/$USER_ID")
        case "$CODE" in
            204|404) STATUS=configured ;;
            *) kc_fail "deleting $BOOT_U returned HTTP $CODE"; return 0 ;;
        esac
    fi

    echo "RESULT hook=keycloak status=$STATUS"
}}
keycloak_hook() {{
    {wait}
    local KC='http://localhost:8106'
    local KC_CFG
    KC_CFG=$(mktemp); chmod 600 "$KC_CFG"
    keycloak_hook_body
    rm -f "$KC_CFG"
}}
keycloak_hook
"""


def render_cassandra_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Cassandra: replace the built-in ``cassandra`` superuser with
    ``nexus-cassandra``.

    The image seeds exactly one account — ``cassandra`` with the password
    ``cassandra`` — which is the guessable default the ``nexus-`` naming
    rule exists to prevent. Cassandra can create a second superuser and
    drop the first, so this hook does that:

    1. Wait until SOME account can sign in — ``nexus-cassandra`` if an
       earlier run made it, ``cassandra``/``cassandra`` otherwise. Waiting
       on the CQL port instead is not enough, and that is measured rather
       than cautious: ``CassandraRoleManager`` creates the default
       superuser on a background task 70 seconds after the native
       transport opens, so a hook keyed on ``nodetool statusbinary`` runs
       while the only account it could use does not exist yet, and every
       statement fails.
    2. If the default is what answered, create ``nexus-cassandra``. If
       that create fails, try ``nexus-cassandra`` once more before
       reporting ``failed``: a concurrent deploy may have created the role
       and dropped the default in between.
    3. Sign in as ``nexus-cassandra`` and ``DROP ROLE IF EXISTS
       cassandra``. You cannot drop the role you are logged in as, which
       is why this is a separate step from the create.

    Nothing secret is rendered into this script and nothing secret reaches
    a ``docker exec`` argument list: ``NEXUS_CASSANDRA_PASSWORD`` comes
    from the container's own environment, and the CREATE statement is
    built inside the container by ``printf`` and piped to ``cqlsh``.

    The create step's output is never printed — a CQL error can quote the
    statement, and the statement holds the password. The sign-in and drop
    steps carry no secret, so the drop's output is forwarded on failure.

    Verified against ``cassandra:5.0.6``: fresh node -> ``configured``,
    second run -> ``already-configured``, and afterwards
    ``cqlsh -u cassandra -p cassandra`` answers
    ``Provided username cassandra and/or password are incorrect``.
    """
    del config, env  # the password is read inside the container
    # Raw string: the body carries shell escapes (\" inside the printf format,
    # \n as printf's newline, line continuations) that must reach the rendered
    # script untouched. Without the r-prefix Python consumes them and the CQL
    # arrives as CREATE ROLE "nexus-cassandra" with the quotes already eaten by
    # the shell — verified by rendering both ways.
    return r"""
cassandra_signin_nexus() {
    docker exec cassandra sh -c \
        'cqlsh -u nexus-cassandra -p "$NEXUS_CASSANDRA_PASSWORD" -e "SELECT role FROM system_auth.roles" >/dev/null' \
        2>/dev/null
}

cassandra_signin_default() {
    docker exec cassandra cqlsh -u cassandra -p cassandra \
        -e "SELECT role FROM system_auth.roles" >/dev/null 2>&1
}

cassandra_hook() {
    # Waiting on the CQL port is NOT enough. CassandraRoleManager creates the
    # default superuser on a background task AFTER the native transport opens
    # — measured on a fresh node at 70s past startup, with `nodetool
    # statusbinary` already reporting `running`. A hook that started then
    # failed to create anything, because the account it signs in as did not
    # exist yet. So the wait is for an account that can actually log in:
    # ours if an earlier run made it, the default otherwise.
    MODE=none
    # $SECONDS, not a counter incremented per sleep: each sign-in attempt
    # opens a CQL connection and can itself take seconds, which a
    # sleep-counter never charges against the deadline.
    SECONDS=0
    while [ "$SECONDS" -lt 300 ]; do
        if cassandra_signin_nexus; then MODE=nexus; break; fi
        if cassandra_signin_default; then MODE=default; break; fi
        sleep 5
    done
    if [ "$MODE" = "none" ]; then
        echo "  ⚠ cassandra: no account could sign in after 300s — skipping admin setup" >&2
        echo "RESULT hook=cassandra status=skipped-not-ready"
        return 0
    fi

    CASSANDRA_STATUS=already-configured
    if [ "$MODE" = "default" ]; then
        if docker exec -i cassandra sh >/dev/null 2>&1 <<'NEXUS_CASSANDRA_CREATE_EOF'
printf "CREATE ROLE IF NOT EXISTS \"nexus-cassandra\" WITH PASSWORD = '%s' AND LOGIN = true AND SUPERUSER = true;\n" "$NEXUS_CASSANDRA_PASSWORD" \
    | cqlsh -u cassandra -p cassandra
NEXUS_CASSANDRA_CREATE_EOF
        then
            CASSANDRA_STATUS=configured
        elif cassandra_signin_nexus; then
            # A concurrent deploy may have created the role and dropped the
            # default between the sign-in above and this create.
            CASSANDRA_STATUS=already-configured
        else
            echo "  ⚠ cassandra: could not create nexus-cassandra" >&2
            echo "RESULT hook=cassandra status=failed"
            return 0
        fi
    fi

    DROP_FAILED=false
    DROP_OUTPUT=$(docker exec cassandra sh -c \
        'cqlsh -u nexus-cassandra -p "$NEXUS_CASSANDRA_PASSWORD" -e "DROP ROLE IF EXISTS cassandra"' 2>&1) \
        || DROP_FAILED=true
    if [ "$DROP_FAILED" = "true" ]; then
        echo "  ⚠ cassandra: could not drop the default superuser: ${DROP_OUTPUT:-(no output)}" >&2
        echo "RESULT hook=cassandra status=failed"
        return 0
    fi

    echo "RESULT hook=cassandra status=$CASSANDRA_STATUS"
}
cassandra_hook
"""


def render_hue_hook(config: NexusConfig, env: BootstrapEnv) -> str:
    """Hue admin seed: create or update a Django superuser.

    Hue makes the first account registered through its web UI a
    superuser, so without this the first visitor to the URL claims the
    administrator. Cloudflare Access already limits who that can be, but
    the account still needs a password this deployment knows.

    One Django shell call does both create and rotate:
    ``get_or_create`` then ``set_password``, which converges an existing
    account on the current Infisical value rather than leaving a stale
    hash behind — the same reason HedgeDoc's hook has a ``--reset``
    fallback. It reports ``configured`` on create and
    ``already-configured`` on update.

    The password reaches the container over stdin and is read from the
    environment inside Python, so it appears in no argument list on
    either side. The username is not secret and goes via ``-e``.

    Verified against ``gethue/hue:20260611-140101``: first run
    ``configured``, second ``already-configured``, and a Django login as
    the seeded account returns 302 with an authenticated session.
    """
    del env
    password = config.hue_admin_password or ""
    if not password:
        return 'echo "RESULT hook=hue status=skipped-not-ready"\n'
    password_q = shlex.quote(password)
    # Raw f-string: the body carries shell escapes — the \" that keep the
    # Python snippet's quotes inside `hue shell -c "..."`, and the trailing
    # backslashes that continue the docker exec line. Without the r-prefix
    # Python consumes both, the snippet's quotes end the shell string early
    # and the hook reports `failed` — verified by rendering it both ways.
    return rf"""
hue_hook() {{
    READY=false
    # $SECONDS: the curl carries its own --max-time 5, which a sleep-counter
    # would not charge against the deadline.
    SECONDS=0
    while [ "$SECONDS" -lt 300 ]; do
        if docker exec hue curl -sf --max-time 5 http://localhost:8888/hue/accounts/login >/dev/null 2>&1; then
            READY=true; break
        fi
        sleep 5
    done
    if [ "$READY" != "true" ]; then
        echo "  ⚠ hue not ready after 300s — skipping admin setup" >&2
        echo "RESULT hook=hue status=skipped-not-ready"
        return 0
    fi

    HUE_ADMIN_PASSWORD={password_q}
    HOOK_FAILED=false
    HOOK_OUTPUT=$(printf '%s' "$HUE_ADMIN_PASSWORD" | docker exec -i \
        -e HUE_ADMIN_USERNAME='{HUE_ADMIN_USERNAME}' hue sh -c '
            HUE_ADMIN_PASSWORD=$(cat)
            export HUE_ADMIN_PASSWORD
            cd /usr/share/hue && ./build/env/bin/hue shell -c "
import os
from django.contrib.auth.models import User
user, created = User.objects.get_or_create(username=os.environ[\"HUE_ADMIN_USERNAME\"])
user.set_password(os.environ[\"HUE_ADMIN_PASSWORD\"])
user.is_superuser = True
user.is_staff = True
user.is_active = True
user.save()
print(\"NEXUS_HUE_RESULT\", \"created\" if created else \"updated\")
"' 2>&1) || HOOK_FAILED=true

    if [ "$HOOK_FAILED" = "true" ]; then
        echo "  ⚠ hue: could not seed the admin account" >&2
        echo "RESULT hook=hue status=failed"
        return 0
    fi
    case "$HOOK_OUTPUT" in
        *"NEXUS_HUE_RESULT created"*) echo "RESULT hook=hue status=configured" ;;
        *"NEXUS_HUE_RESULT updated"*) echo "RESULT hook=hue status=already-configured" ;;
        *) echo "  ⚠ hue: admin setup produced no recognisable result" >&2
           echo "RESULT hook=hue status=failed" ;;
    esac
}}
hue_hook
"""


_HOOK_REGISTRY: dict[str, HookRenderer] = {
    # REST first-init hooks
    "portainer": render_portainer_hook,
    "n8n": render_n8n_hook,
    "metabase": render_metabase_hook,
    "lakefs": render_lakefs_hook,
    "openmetadata": render_openmetadata_hook,
    # docker-exec CLI hooks
    "redpanda": render_redpanda_hook,
    "superset": render_superset_hook,
    # Remaining REST + docker-exec admin-setups
    "uptime-kuma": render_uptime_kuma_hook,
    "garage": render_garage_hook,
    "wikijs": render_wikijs_hook,
    "dify": render_dify_hook,
    "windmill": render_windmill_hook,
    "sftpgo": render_sftpgo_hook,
    "hedgedoc": render_hedgedoc_hook,
    # Creates the `unity` catalog the Spark config names. A fresh PostgreSQL
    # metastore starts empty, so without this every query 404s.
    "unity-catalog": render_unity_catalog_hook,
    # Bootstraps the server and creates the `nexus` Iceberg warehouse on R2.
    # A fresh Lakekeeper has neither, and without both the catalogue answers
    # /health while holding nothing an Iceberg client can open.
    "lakekeeper": render_lakekeeper_hook,
    # Creates `nexus-neo4j` and drops the built-in `neo4j` user, which is the
    # only account the image can seed.
    "neo4j": render_neo4j_hook,
    # Same shape for Cassandra: creates `nexus-cassandra` and drops the
    # built-in `cassandra` superuser, whose password is `cassandra`.
    "cassandra": render_cassandra_hook,
    # Seeds the Django superuser. Hue otherwise hands the administrator
    # account to whoever registers through the web UI first.
    "hue": render_hue_hook,
    # Hands the master realm from the throwaway `nexus-bootstrap` admin to the
    # permanent one Infisical lists, then deletes `nexus-bootstrap`.
    "keycloak": render_keycloak_hook,
    # pg-ducklake bootstrap re-apply (handles cred rotation on
    # persistent-volume deploys where the entrypoint-initdb scripts
    # only ran on first init).
    "pg-ducklake": render_pg_ducklake_hook,
    # Creates the read-only role PostgREST uses for requests without a token.
    "postgrest": render_postgrest_hook,
}


# Python-side hooks — separate registry because their orchestration
# shape differs from bash renderers: they need to issue multiple SSH
# round-trips with Python-side mutation in between.
PythonHookFn = Callable[[NexusConfig, ScriptRunner], HookResult]


def _filestash_python_hook(config: NexusConfig, runner: ScriptRunner) -> HookResult:
    """Adapter: pin the (config, runner) signature for the registry."""
    return configure_filestash(config, script_runner=runner)


_PYTHON_HOOK_REGISTRY: dict[str, PythonHookFn] = {
    "filestash": _filestash_python_hook,
}

# Single-source-of-truth invariant: a name lives in exactly one registry.
# A name in both would silently double-dispatch in run_admin_setups (one
# bash run + one python run). Checked at import time so any future
# refactor that violates the invariant fails the test suite, not
# production. If you genuinely need cross-registry routing, route via a
# wrapper function that lives in only one registry.
if _overlap := set(_HOOK_REGISTRY) & set(_PYTHON_HOOK_REGISTRY):
    raise RuntimeError(f"hook names in both registries: {sorted(_overlap)}")


def supported_hooks() -> tuple[str, ...]:
    """All service names with admin-setup hooks (bash + python families).

    Order: bash-registry insertion order, then python-registry insertion
    order. ``dict.fromkeys`` preserves order while de-duplicating —
    redundant given the import-time invariant above, but defence in depth
    if a future refactor weakens that assertion.
    """
    return tuple(dict.fromkeys((*_HOOK_REGISTRY, *_PYTHON_HOOK_REGISTRY)))


# ---------------------------------------------------------------------------
# Bash rendering: combine per-hook renderers into one server-side script.
# ---------------------------------------------------------------------------


def render_remote_script(
    *,
    config: NexusConfig,
    env: BootstrapEnv,
    enabled_hooks: list[str],
) -> str:
    """Render the combined bash script for all enabled admin-setup hooks.

    Each hook is rendered as a self-contained bash function that emits
    exactly one ``RESULT hook=<name> status=<...>`` line. A failure in
    one hook does NOT propagate (each hook function uses ``return 0``
    on its bail-out paths and the orchestrator script has no
    ``set -e`` in the outer scope).

    Hook execution is sequential (NOT parallel). **Order matches the
    caller-provided ``enabled_hooks`` argument** — NOT
    ``_HOOK_REGISTRY`` insertion order. Callers (the CLI in
    ``__main__._services_configure``) determine the order; the
    registry is only a name → renderer map.

    KNOWN-LIMITATION: hooks run sequentially. Several of them
    (Portainer, LakeFS, OpenMetadata) are independent and could run
    in parallel; sequential wall-time can reach ~``sum(per-hook
    timeouts)`` — about 7 minutes worst case for the currently-shipped
    hooks. A future paramiko + asyncio refactor would naturally
    restore parallelism via ``asyncio.gather``. Until then we accept
    the increased wall-time in exchange for predictable, easy-to-grep
    linear logs.
    """
    parts: list[str] = ["set -u  # -e omitted: hook failures must not abort the orchestrator\n"]
    for name in enabled_hooks:
        # Defence in depth: drop any hook name with shell-meta chars
        # before interpolating into the rendered bash. Logged to local
        # stderr (NOT into the rendered script — we cannot trust the
        # value enough to embed it). Production callers should never
        # hit this path; the orchestrator's $ENABLED_SERVICES is
        # alphanumeric + dash by tofu-output construction.
        if not _VALID_HOOK_NAME_RE.fullmatch(name):
            sys.stderr.write(f"  ⚠ Dropped hook with unsafe name: {name!r}\n")
            continue
        renderer = _HOOK_REGISTRY.get(name)
        if renderer is None:
            # Unknown but well-formed hook → emit a skip line so the
            # operator can see the name in the workflow log.
            parts.append(f'echo "RESULT hook={name} status=skipped-not-ready"\n')
            continue
        parts.append(renderer(config, env))
    return "".join(parts)


def parse_results(stdout: str) -> tuple[HookResult, ...]:
    """Extract one HookResult per ``RESULT hook=…`` line in remote stdout.

    Both regex groups (``name``, ``status``) are required by
    ``_RESULT_LINE_RE`` — ``finditer`` only yields matches where
    every group captured something — so ``m.group(name)`` is
    statically guaranteed non-None. The ``cast`` pins the status
    string to its Literal-typed alias for the typed dataclass
    constructor (replaces the previous ``# type: ignore[arg-type]``
    suppression).
    """
    return tuple(
        HookResult(name=m.group("name"), status=cast("HookStatus", m.group("status")))
        for m in _RESULT_LINE_RE.finditer(stdout)
    )


# ---------------------------------------------------------------------------
# End-to-end orchestration
# ---------------------------------------------------------------------------


def run_admin_setups(
    config: NexusConfig,
    env: BootstrapEnv,
    enabled: list[str],
    *,
    script_runner: ScriptRunner | None = None,
) -> SetupResult:
    """Render → exec → parse, dispatching to bash or python hook family.

    ``enabled`` is the full enabled-services list (the same shape
    used everywhere else in the package). Hooks are filtered to those
    that have an entry in either ``_HOOK_REGISTRY`` (bash-rendered)
    or ``_PYTHON_HOOK_REGISTRY`` (Python-side, e.g. Filestash);
    unknown services are dropped silently (they belong to other
    modules: seeder, compose_runner, future hooks).

    Returns :class:`SetupResult` with one :class:`HookResult` per
    enabled+supported hook. Bash hooks that report no RESULT line
    (e.g. a server-side ssh failure mid-script) are reflected as
    ``status=failed`` for accountability.
    """
    bash_hooks = [s for s in enabled if s in _HOOK_REGISTRY]
    py_hooks = [s for s in enabled if s in _PYTHON_HOOK_REGISTRY]
    if not bash_hooks and not py_hooks:
        return SetupResult(hooks=())

    runner = script_runner or (lambda s: _remote.ssh_run_script(s))

    bash_results: tuple[HookResult, ...] = ()
    if bash_hooks:
        script = render_remote_script(config=config, env=env, enabled_hooks=bash_hooks)
        completed = runner(script)
        # Forward remote ⚠ warnings + "  ✓/✗" lines to local stderr
        # (Modul-1.2 Round-4 pattern); strip the RESULT wire-format lines.
        for line in completed.stdout.splitlines():
            if not line.startswith("RESULT hook="):
                sys.stderr.write(line + "\n")
        parsed = parse_results(completed.stdout)
        parsed_names = {r.name for r in parsed}
        # Any enabled bash-hook with no RESULT line counts as failed.
        missing = tuple(
            HookResult(name=h, status="failed") for h in bash_hooks if h not in parsed_names
        )
        bash_results = tuple(parsed) + missing

    py_results: list[HookResult] = []
    for name in py_hooks:
        hook_fn = _PYTHON_HOOK_REGISTRY[name]
        py_results.append(hook_fn(config, runner))

    return SetupResult(hooks=bash_results + tuple(py_results))


# Re-export the keys for tests that want to discover them programmatically.
__all__ = [
    "HookResult",
    "HookStatus",
    "SetupResult",
    "configure_filestash",
    "parse_results",
    "render_lakefs_hook",
    "render_metabase_hook",
    "render_n8n_hook",
    "render_openmetadata_hook",
    "render_portainer_hook",
    "render_redpanda_hook",
    "render_remote_script",
    "render_superset_hook",
    "run_admin_setups",
    "supported_hooks",
]
