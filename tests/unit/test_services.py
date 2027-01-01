"""Tests for nexus_deploy.services.

Eight round-tagged invariant tests (one per hardening round) plus
per-spec snapshots, exec'd-bash regression tests for the JSON
build + idempotent-skip dispatch, and CLI integration covering rc=0/1/2.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from nexus_deploy.config import NexusConfig
from nexus_deploy.infisical import BootstrapEnv
from nexus_deploy.services import (
    _UPTIME_KUMA_SETUP_JS,
    HookResult,
    SetupResult,
    _filestash_has_external,
    _filestash_has_hetzner,
    _filestash_has_r2,
    _filestash_mutate_config,
    _filestash_primary_backend,
    _filestash_s3_connections,
    _filestash_s3_params,
    _parse_filestash_pull_output,
    _render_filestash_pull_script,
    _render_filestash_push_script,
    configure_filestash,
    parse_results,
    render_cassandra_hook,
    render_dify_hook,
    render_garage_hook,
    render_hedgedoc_hook,
    render_hue_hook,
    render_keycloak_hook,
    render_lakefs_hook,
    render_lakekeeper_hook,
    render_metabase_hook,
    render_n8n_hook,
    render_neo4j_hook,
    render_openmetadata_hook,
    render_pg_ducklake_hook,
    render_portainer_hook,
    render_postgrest_hook,
    render_redpanda_hook,
    render_remote_script,
    render_sftpgo_hook,
    render_superset_hook,
    render_unity_catalog_hook,
    render_uptime_kuma_hook,
    render_wikijs_hook,
    render_windmill_hook,
    run_admin_setups,
    supported_hooks,
)


def _make_config(**overrides: Any) -> NexusConfig:
    """Build a NexusConfig with minimal credentials for every admin-setup
    hook that consumes them: REST hooks (Portainer, n8n, Metabase,
    LakeFS, OpenMetadata), docker-exec hooks (RedPanda, Superset),
    Filestash, plus Wiki.js / Dify / Windmill / SFTPGo (with R2 vfs).
    Garage doesn't need credentials in this fixture (its admin token
    comes via .env, not via the rendered hook)."""
    defaults: dict[str, Any] = {
        "admin_username": "admin",
        "portainer_admin_password": "p-pass",
        "n8n_admin_password": "n-pass",
        "metabase_admin_password": "m-pass",
        # Deliberately NOT shaped like an AWS access key (AKIA prefix)
        # to avoid false-positive secret-scanner alerts in CI/GitHub.
        "lakefs_admin_access_key": "FAKE-LAKEFS-ACCESS-KEY-1234",
        "lakefs_admin_secret_key": "secret-lakefs-key",
        "openmetadata_admin_password": "om-pass-Complex1!",
        "hetzner_s3_bucket_lakefs": "my-bucket",
        # docker-exec hooks
        "redpanda_admin_password": "rp-pass",
        "superset_admin_password": "su-pass",
        "hedgedoc_admin_password": "hd-admin-pass",
        # additional admin-setup hooks
        "kuma_admin_password": "kuma-pass",
        "wikijs_admin_password": "wiki-pass",
        "dify_admin_password": "dify-pass",
        "windmill_admin_password": "wm-admin-pass",
        "windmill_superadmin_secret": "wm-secret",
        "sftpgo_admin_password": "sftpgo-admin",
        "sftpgo_user_password": "sftpgo-user",
        "r2_data_bucket": "r2-bucket",
        "r2_data_endpoint": "https://r2.example.com",
        "r2_data_access_key": "r2-ak",
        "r2_data_secret_key": "r2-sk",
        "keycloak_admin_password": "KcAdminPw123",
        "keycloak_bootstrap_password": "KcBootPw456",
    }
    defaults.update(overrides)
    return NexusConfig.from_secrets_json(json.dumps(defaults))


def _make_env(admin_email: str = "ops@example.com") -> BootstrapEnv:
    return BootstrapEnv(domain="example.com", admin_email=admin_email)


# ---------------------------------------------------------------------------
# supported_hooks — registry contract
# ---------------------------------------------------------------------------


def test_supported_hooks_contains_all_specs() -> None:
    """5 REST hooks + 3 docker-exec hooks + Filestash (python) +
    10 additional admin-setups."""
    assert set(supported_hooks()) == {
        # REST first-init
        "portainer",
        "n8n",
        "metabase",
        "lakefs",
        "openmetadata",
        # docker-exec CLI
        "redpanda",
        "superset",
        "hedgedoc",
        # python-side mutation
        "filestash",
        # additional admin-setups
        "uptime-kuma",
        "garage",
        "wikijs",
        "dify",
        # Creates the `unity` catalog the Spark config names; a fresh
        # PostgreSQL metastore has none, so every query would 404.
        "unity-catalog",
        # Bootstraps the Lakekeeper server and creates the `nexus` Iceberg
        # warehouse. A fresh install has neither, and creating a warehouse
        # before the bootstrap returns 404 ProjectNotFound.
        "lakekeeper",
        "windmill",
        "sftpgo",
        # pg-ducklake bootstrap-SQL re-apply
        "pg-ducklake",
        # Creates `nexus-neo4j` and drops the image's built-in `neo4j` user.
        "neo4j",
        # Same shape: creates `nexus-cassandra` and drops the built-in
        # `cassandra` superuser, whose password is `cassandra`.
        "cassandra",
        # Seeds Hue's Django superuser; it otherwise goes to whoever
        # registers through the web UI first.
        "hue",
        # Hands the master realm from `nexus-bootstrap` to the permanent admin.
        "keycloak",
        # Creates `web_anon`, the read-only role for requests without a token.
        "postgrest",
    }


# ---------------------------------------------------------------------------
# Per-hook renderers — basic shape + skip-on-missing-credential
# ---------------------------------------------------------------------------


def test_render_portainer_hook_basic() -> None:
    script = render_portainer_hook(_make_config(), _make_env())
    assert "portainer_hook()" in script
    assert "/api/users/admin/init" in script
    assert "RESULT hook=portainer status=" in script


def test_render_portainer_hook_skips_when_password_empty() -> None:
    """Missing admin password → skipped-not-ready, not failed."""
    config = _make_config(portainer_admin_password="")
    script = render_portainer_hook(config, _make_env())
    assert script.strip() == 'echo "RESULT hook=portainer status=skipped-not-ready"'


def test_render_portainer_hook_checks_before_it_writes() -> None:
    """The admin pre-check must precede the init POST.

    Order is the whole point: if the POST came first, a re-run would
    hit the conflict path and depend on the backstop rather than
    avoiding the write entirely. Compare positions rather than mere
    presence, which a reordering would not catch.
    """
    script = render_portainer_hook(_make_config(), _make_env())
    assert script.index("/api/users/admin/check") < script.index("/api/users/admin/init")


def test_render_portainer_hook_never_echoes_the_response_body() -> None:
    """Only the status code may be logged on failure.

    This hook POSTs credentials; its error payload is not something to
    echo into a public CI log. The diagnostic carries the two codes and
    nothing else.
    """
    script = render_portainer_hook(_make_config(), _make_env())
    assert "-o /dev/null" in script  # response discarded, code kept via -w
    assert 'echo "$RESP"' not in script
    assert "$INIT_CODE" in script


def test_render_portainer_hook_treats_any_2xx_as_configured() -> None:
    """Success is a 2xx class, not one hardcoded code.

    The previous revision looked for `"Id"` in the body; keying on the
    class keeps the hook correct if Portainer answers 201 instead.
    """
    script = render_portainer_hook(_make_config(), _make_env())
    assert "2??)" in script


def test_render_portainer_hook_captures_a_single_status_code() -> None:
    """`|| echo "000"` would double curl's own transport code.

    On a connection failure curl writes ``000`` through ``-w`` *and*
    exits non-zero, so the fallback appends a second one and the
    capture becomes the six-character ``000000``. Harmless where a
    value is only equality-tested against a success code — this hook
    prints it and branches on it.
    """
    script = render_portainer_hook(_make_config(), _make_env())
    assert "/api/users/admin/check' 2>/dev/null || true)" in script
    assert "--data-binary @- 2>/dev/null || true)" in script
    assert script.count("${ADMIN_CHECK:-000}") == 1
    assert script.count("${INIT_CODE:-000}") == 1
    # The shared readiness preamble still carries the older
    # `|| echo "000"`; it is only equality-tested there, so it is left
    # alone rather than changed under an unrelated PR.
    assert 'echo "000"' in script


def test_render_n8n_hook_uses_admin_email_from_env() -> None:
    """n8n needs admin_email — comes from BootstrapEnv, not NexusConfig."""
    script = render_n8n_hook(_make_config(), _make_env(admin_email="alice@example.com"))
    assert "alice@example.com" in script


def test_render_n8n_hook_skips_when_email_empty() -> None:
    """Missing admin_email → skipped (uniform with missing password)."""
    script = render_n8n_hook(_make_config(), _make_env(admin_email=""))
    assert script.strip() == 'echo "RESULT hook=n8n status=skipped-not-ready"'


def test_render_metabase_hook_skips_when_password_empty() -> None:
    script = render_metabase_hook(_make_config(metabase_admin_password=""), _make_env())
    assert script.strip() == 'echo "RESULT hook=metabase status=skipped-not-ready"'


def test_render_lakefs_hook_skips_when_keys_empty() -> None:
    script = render_lakefs_hook(
        _make_config(lakefs_admin_access_key="", lakefs_admin_secret_key=""),
        _make_env(),
    )
    assert script.strip() == 'echo "RESULT hook=lakefs status=skipped-not-ready"'


def test_render_lakefs_hook_pins_host_port_8000() -> None:
    """R-port: LakeFS compose maps 8000:8000. Hook MUST hit
    localhost:8000 from the SSH host. Pinned to catch port-mapping
    drift if the compose file changes (and to defend against a
    repeat of the cross-hook search-replace bug from PR #529 R1
    that incorrectly pushed LakeFS to 8200 alongside Windmill)."""
    script = render_lakefs_hook(_make_config(), _make_env())
    assert "localhost:8000" in script
    assert "localhost:8200" not in script


def test_render_openmetadata_hook_skips_when_password_empty() -> None:
    script = render_openmetadata_hook(_make_config(openmetadata_admin_password=""), _make_env())
    assert script.strip() == 'echo "RESULT hook=openmetadata status=skipped-not-ready"'


def test_render_metabase_hook_uses_admin_email() -> None:
    script = render_metabase_hook(_make_config(), _make_env())
    assert "ops@example.com" in script
    assert "/api/setup" in script


@pytest.mark.parametrize(
    ("properties", "setup", "status", "stderr"),
    [
        (
            '{"has-user-setup": false, "setup-token": "t"}',
            '{"id": "SESSION"}\n200',
            "configured",
            "",
        ),
        # v0.60 still answers with a token once the admin exists.
        ('{"has-user-setup": true, "setup-token": "t"}', "unused", "already-configured", ""),
        ('{"has-user-setup": false, "setup-token": "t"}', "\n000", "failed", "got no HTTP answer"),
        (
            '{"has-user-setup": false, "setup-token": "t"}',
            '{"errors": {}}\n400',
            "failed",
            "setup returned HTTP 400 without a session id\n",
        ),
        ('{"has-user-setup": false, "setup-token": null}', "unused", "failed", "no setup token"),
        ("", "unused", "failed", "no setup token"),
    ],
)
def test_metabase_hook_reports_what_metabase_answers(
    tmp_path: Path, properties: str, setup: str, status: str, stderr: str
) -> None:
    """Runs the rendered hook against a curl that answers like Metabase."""
    (tmp_path / "properties").write_text(properties)
    (tmp_path / "setup").write_text(setup)
    here = shlex.quote(str(tmp_path))
    curl = tmp_path / "curl"
    curl.write_text(
        "#!/bin/bash\n"
        f'case "$*" in\n'
        f"  */api/health*) echo 200 ;;\n"
        f"  */api/session/properties*) cat {here}/properties ;;\n"
        f"  */api/setup*) cat > {here}/posted; cat {here}/setup ;;\n"
        "esac\n"
    )
    curl.chmod(0o755)
    script = render_metabase_hook(_make_config(), _make_env())
    out = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
    )
    assert f"RESULT hook=metabase status={status}\n" in out.stdout
    assert stderr in out.stderr
    assert "SESSION" not in out.stdout + out.stderr
    assert (tmp_path / "posted").exists() == (setup != "unused")


def test_render_lakefs_hook_picks_hetzner_when_both_bucket_and_server_set() -> None:
    """Storage namespace selection requires BOTH
    `hetzner_s3_bucket_lakefs` AND `hetzner_s3_server` to be set
    to land in the s3:// namespace.

    Test fixture intentionally uses a non-URL-shaped server value
    (``hetzner-s3-fake-host``) to avoid CodeQL's "Incomplete URL
    substring sanitization" false-positive — the rule fires on
    ``"foo.com" in some_url`` patterns intended for security
    decisions, but this assertion just checks rendered-bash content.
    """
    script = render_lakefs_hook(
        _make_config(
            hetzner_s3_bucket_lakefs="b1",
            hetzner_s3_server="hetzner-s3-fake-host",
        ),
        _make_env(),
    )
    assert "b1" in script
    assert "hetzner-s3-fake-host" in script
    # The if-condition tests both vars
    assert '[ -n "$HETZNER_BUCKET" ] && [ -n "$HETZNER_SERVER" ]' in script


def test_render_lakefs_hook_falls_back_to_local_when_no_hetzner() -> None:
    script = render_lakefs_hook(
        _make_config(hetzner_s3_bucket_lakefs="", hetzner_s3_server=""), _make_env()
    )
    assert "local://data/lakefs/" in script
    assert "local-storage" in script


def test_render_lakefs_hook_falls_back_when_only_bucket_set_no_server() -> None:
    """Round-7 finding: bucket alone is NOT enough — endpoint is also
    required. Without the server, lakefs has no way to read/write S3.
    Both inputs are required; we enforce that here."""
    config = _make_config(hetzner_s3_bucket_lakefs="b1", hetzner_s3_server="")
    script = render_lakefs_hook(config, _make_env())
    # Both fields are present in the rendered script (their values
    # get baked in), but at runtime the AND-check will land in the
    # local:// branch because HETZNER_SERVER is empty. We pin the
    # AND-check structure here.
    assert '[ -n "$HETZNER_BUCKET" ] && [ -n "$HETZNER_SERVER" ]' in script


def test_render_openmetadata_hook_3_step_flow() -> None:
    """Login (default-pwd) → changePassword → verify-login."""
    script = render_openmetadata_hook(_make_config(), _make_env())
    # All three POST endpoints appear
    assert script.count("/api/v1/users/login") == 2  # login + verify
    assert "/api/v1/users/changePassword" in script
    # System-version probe (custom wait, not _render_wait_healthy)
    assert "/api/v1/system/version" in script


# ---------------------------------------------------------------------------
# docker-exec hooks (RedPanda, Superset)
# ---------------------------------------------------------------------------


def test_render_redpanda_hook_basic() -> None:
    script = render_redpanda_hook(_make_config(), _make_env())
    assert "redpanda_hook()" in script
    # Wait via docker exec curl (admin API not exposed externally)
    assert "docker exec redpanda curl" in script
    # rpk SASL user create + cluster config
    assert '-X POST "$RP_URL"' in script
    assert "rpk cluster config set superusers" in script
    # Verify via /v1/security/users
    assert "/v1/security/users" in script
    assert "RESULT hook=redpanda" in script


def test_render_redpanda_hook_skips_when_password_empty() -> None:
    script = render_redpanda_hook(_make_config(redpanda_admin_password=""), _make_env())
    assert script.strip() == 'echo "RESULT hook=redpanda status=skipped-not-ready"'


def test_render_redpanda_hook_password_via_stdin_not_argv() -> None:
    """R4 — RedPanda password reaches docker exec via stdin, NOT
    via ``-e RPK_PASS=value`` (which would put it in docker's argv
    on the host). The host-argv leak surface is closed; the password
    only ever reaches the redpanda container via stdin.
    """
    canary = "RP-CANARY-X1Y2Z3"
    script = render_redpanda_hook(_make_config(redpanda_admin_password=canary), _make_env())
    assert canary in script  # appears as bash var assignment
    # No `docker exec -e <var>=<canary>` form (would leak via host ps)
    for line in script.splitlines():
        if "docker exec -e" in line:
            assert canary not in line, f"Password leaked into docker exec -e argv: {line!r}"
    # Pipe-to-stdin form must be present
    assert "printf '%s' \"$RP_BODY\" | docker exec -i redpanda" in script
    assert "docker exec -i redpanda" in script


def test_render_redpanda_hook_restart_with_firewall_override() -> None:
    """RedPanda restart honours docker-compose.firewall.yml when present."""
    script = render_redpanda_hook(_make_config(), _make_env())
    assert "docker-compose.firewall.yml" in script
    # Both branches: with-firewall and without-firewall
    assert "-f docker-compose.yml -f docker-compose.firewall.yml restart" in script


def test_render_redpanda_hook_uses_curl_dash_f_for_status_check() -> None:
    """Round-1 finding on PR #515: `curl -s` returns 0 even on 5xx, so
    the wait loop could break on a 503 response and run SASL setup
    too early. Switched to `curl -sf` which fails on 4xx/5xx —
    enforces a true 200-OK before proceeding.
    """
    script = render_redpanda_hook(_make_config(), _make_env())
    # No bare `curl -s` invocations against the readiness endpoint
    for line in script.splitlines():
        if "/v1/status/ready" in line and "curl -s " in line:
            raise AssertionError(
                f"Use 'curl -sf' for HTTP-status check on /v1/status/ready: {line!r}"
            )
    # Both wait loops use -sf
    assert script.count("curl -sf") >= 3  # initial wait + post-restart wait + verify


def test_render_redpanda_hook_rotation_updates_without_deleting() -> None:
    """Rotation must propagate, and must not open a window with no user.

    History: a naive first version never synced the password on a second
    run, so an Infisical rotation silently broke clients. The fix was
    try-create-first, then delete + recreate on "already exists" — which
    left a brief moment with no SASL user, accepted at the time as the
    price of rotating.

    The Admin API removes that trade. Measured on v24.3.1: POST returns
    500 "User already exists" on a duplicate, and PUT updates the
    password in place. So the delete is gone, and its absence is the
    property worth pinning — a future edit reintroducing it would
    reintroduce the window.
    """
    script = render_redpanda_hook(_make_config(), _make_env())

    assert "rpk acl user delete" not in script, (
        "the rotation path must not delete the user: PUT updates the "
        "password in place, and a delete reopens the no-user window"
    )
    create_idx = script.find('-X POST "$RP_URL"')
    update_idx = script.find('-X PUT "$RP_URL/nexus-redpanda"')
    assert create_idx >= 0, "POST must create the user"
    assert update_idx >= 0, "PUT must handle the rotation case"
    assert create_idx < update_idx, "PUT is only reached after POST reports a duplicate"
    assert "already exists" in script
    assert "USER_EXISTED=true" in script
    assert "USER_EXISTED=false" in script


def test_render_redpanda_hook_does_not_use_password_stdin() -> None:
    """`rpk acl user create` has no --password-stdin flag.

    Measured against the image this stack runs:

        $ docker run --rm --entrypoint rpk \
              redpandadata/redpanda:v24.3.1 acl user create --help
        --password string    New user's password

    A comment in the hook once claimed the flag was "confirmed available
    on the pinned v24.3 image"; the deploy of 2026-09-06 failed with
    `unknown flag: --password-stdin` and the broker was left without its
    SASL user. The same flag had already been reverted once in 7c3c530.
    Twice is enough to pin it.
    """
    script = render_redpanda_hook(_make_config(), _make_env())

    # Comment lines are stripped first. The hook explains at length why
    # the flag is not used, so a naive substring check would match its
    # own explanation -- the same trap the workflow guardrails hit when
    # they read prose as if it were a command.
    commands = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert "--password-stdin" not in commands
    assert "rpk acl user create" not in commands


def test_render_redpanda_hook_cluster_config_set_failure_propagates() -> None:
    """Round-1 finding: an earlier implementation swallowed
    `rpk cluster config set superusers` failures — could mark the hook
    as `configured` while the user had no permissions. Now: capture the
    result, fail loudly.
    """
    script = render_redpanda_hook(_make_config(), _make_env())
    # The result is captured (NOT discarded via >/dev/null)
    assert "SUPER_RESULT=$(docker exec redpanda rpk cluster config set superusers" in script
    # And checked for success
    assert "if ! echo \"$SUPER_RESULT\" | grep -qi 'success\\|updated\\|set'" in script


def test_render_redpanda_hook_restart_only_on_first_setup() -> None:
    """Round-1 finding: legacy restarted unconditionally on every
    spin-up, briefly interrupting clients for no benefit on re-runs.
    Now: restart only when USER_EXISTED=false (= first setup).
    """
    script = render_redpanda_hook(_make_config(), _make_env())
    # The restart is gated on USER_EXISTED
    assert 'if [ "$USER_EXISTED" = "false" ]; then' in script
    # And the restart commands are inside that gate (one of them at least)
    restart_idx = script.find("docker compose restart")
    gate_idx = script.find('if [ "$USER_EXISTED" = "false" ]')
    assert gate_idx >= 0, "USER_EXISTED gate must be present"
    assert restart_idx > gate_idx, "Restart must be inside the USER_EXISTED=false branch"


def test_render_redpanda_hook_restart_failure_propagates_to_failed() -> None:
    """Round-2 finding: legacy `|| true` swallowed restart failures
    — if `docker compose restart` returned non-zero, the SASL
    listener config never picked up the change but the hook still
    reported success. Now: capture restart's exit code, mark hook
    as failed if restart returned non-zero.
    """
    script = render_redpanda_hook(_make_config(), _make_env())
    # Restart command captures exit code
    assert "RESTART_RC=0" in script
    assert "|| RESTART_RC=$?" in script
    # And checks for non-zero before continuing
    assert 'if [ "$RESTART_RC" -ne 0 ]; then' in script
    # No bare `|| true` after `docker compose restart` (would hide failures)
    for line in script.splitlines():
        if "docker compose" in line and "restart" in line and "|| true" in line:
            raise AssertionError(
                f"docker compose restart must capture exit code, not || true: {line!r}"
            )


def test_render_superset_hook_basic() -> None:
    script = render_superset_hook(_make_config(), _make_env())
    assert "superset_hook()" in script
    assert "/health" in script
    assert "fab create-admin" in script
    assert "fab reset-password" in script  # idempotent fallback
    assert "RESULT hook=superset" in script


def test_render_superset_hook_skips_when_password_empty() -> None:
    script = render_superset_hook(_make_config(superset_admin_password=""), _make_env())
    assert script.strip() == 'echo "RESULT hook=superset status=skipped-not-ready"'


def test_render_superset_hook_skips_when_email_empty() -> None:
    script = render_superset_hook(_make_config(), _make_env(admin_email=""))
    assert script.strip() == 'echo "RESULT hook=superset status=skipped-not-ready"'


def test_render_superset_hook_password_via_stdin_not_argv() -> None:
    """R4 — Superset password piped via stdin to ``docker exec -i``.

    Both ``fab create-admin`` and ``fab reset-password`` get the
    password via the in-container ``PASS`` shell var; the host-
    visible argv is just ``docker exec -i superset sh -c '...'``.
    """
    canary = "SU-CANARY-A1B2C3"
    script = render_superset_hook(_make_config(superset_admin_password=canary), _make_env())
    assert canary in script  # appears as bash var assignment
    # The literal canary must NOT appear after `docker exec` on any line
    for line in script.splitlines():
        idx_docker = line.find("docker exec")
        if idx_docker >= 0:
            idx_canary = line.find(canary)
            if idx_canary > idx_docker:
                raise AssertionError(f"Password leaked into docker exec argv: {line!r}")
    # Pipe-to-stdin form must be present (twice — create-admin + reset-password)
    assert script.count("printf '%s' \"$SUPERSET_PASSWORD\" |") == 2


def test_render_superset_hook_email_via_dash_e_not_argv() -> None:
    """admin_email is non-secret → ``-e ADMIN_EMAIL=`` (host argv
    visible but harmless). This pin documents the deliberate split:
    only secrets go via stdin; non-secrets stay readable in the
    rendered bash for debug-ability."""
    script = render_superset_hook(_make_config(), _make_env(admin_email="ops@example.com"))
    assert '-e ADMIN_EMAIL="$ADMIN_EMAIL"' in script


# ---------------------------------------------------------------------------
# HedgeDoc admin-seed (manage_users CLI via docker exec)
# ---------------------------------------------------------------------------


def test_render_hedgedoc_hook_basic() -> None:
    script = render_hedgedoc_hook(_make_config(), _make_env())
    assert "hedgedoc_hook()" in script
    assert "/status" in script  # readiness wait
    assert "manage_users --add" in script  # primary path
    assert "manage_users --reset" in script  # idempotent fallback
    assert "RESULT hook=hedgedoc" in script


def test_render_hedgedoc_hook_skips_when_password_empty() -> None:
    script = render_hedgedoc_hook(_make_config(hedgedoc_admin_password=""), _make_env())
    assert script.strip() == 'echo "RESULT hook=hedgedoc status=skipped-not-ready"'


def test_render_hedgedoc_hook_skips_when_email_empty() -> None:
    script = render_hedgedoc_hook(_make_config(), _make_env(admin_email=""))
    assert script.strip() == 'echo "RESULT hook=hedgedoc status=skipped-not-ready"'


def test_render_hedgedoc_hook_password_via_stdin_not_argv() -> None:
    """HedgeDoc password piped via stdin to ``docker exec -i``. Same
    secret-handling pattern as the Superset hook: the cleartext
    password reaches the in-container ``PASS`` shell var via
    stdin, the host-visible argv is just ``docker exec -i hedgedoc
    sh -c '...'``. Cleartext NEVER appears after `docker exec` on
    any line.
    """
    canary = "HD-CANARY-X9Y8Z7"
    script = render_hedgedoc_hook(_make_config(hedgedoc_admin_password=canary), _make_env())
    assert canary in script  # appears as bash var assignment
    for line in script.splitlines():
        idx_docker = line.find("docker exec")
        if idx_docker >= 0:
            idx_canary = line.find(canary)
            if idx_canary > idx_docker:
                raise AssertionError(f"Password leaked into docker exec argv: {line!r}")
    # Pipe-to-stdin form must appear twice (--add + --reset fallback)
    assert script.count("printf '%s' \"$HEDGEDOC_ADMIN_PASSWORD\" |") == 2


def test_render_hedgedoc_hook_email_via_dash_e_not_argv() -> None:
    """admin_email is non-secret → ``-e HEDGEDOC_ADMIN_EMAIL=`` (host
    argv visible but harmless). Same split as Superset."""
    script = render_hedgedoc_hook(_make_config(), _make_env(admin_email="ops@example.com"))
    assert '-e HEDGEDOC_ADMIN_EMAIL="$HEDGEDOC_ADMIN_EMAIL"' in script


# ---------------------------------------------------------------------------
# Uptime Kuma, Garage, Wiki.js, Dify, Windmill, SFTPGo
# ---------------------------------------------------------------------------


# Running containers as `docker inspect` lists them. The stack "web" publishes a
# TCP and a UDP port; it also declares a port, and so does its database. The
# stack "db" publishes nothing.
_KUMA_INSPECT = json.dumps(
    [
        {
            "Name": "/web",
            "Config": {"Labels": {"com.docker.compose.project": "web"}},
            "NetworkSettings": {
                "Ports": {
                    "9000/tcp": [{"HostIp": "::", "HostPort": "9002"}],
                    "53/udp": [{"HostIp": "::", "HostPort": "53"}],
                    "9001/tcp": None,
                }
            },
        },
        {
            "Name": "/web-db",
            "Config": {"Labels": {"com.docker.compose.project": "web"}},
            "NetworkSettings": {"Ports": {"5432/tcp": None}},
        },
        {
            "Name": "/postgres",
            "Config": {"Labels": {"com.docker.compose.project": "db"}},
            "NetworkSettings": {"Ports": {"5432/tcp": None, "99/udp": None}},
        },
        {"Name": "/cli", "Config": {"Labels": {}}, "NetworkSettings": {"Ports": {}}},
    ]
)


def _run_kuma_hook(
    tmp_path: Path, answer: str, *, inspect: str = _KUMA_INSPECT, http: str = "200"
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the rendered hook with docker and curl replaced; jq is the real one.

    As the real script does, the container exits non-zero on a failure. The
    shell options are those of ``render_remote_script``.
    """
    received = tmp_path / "stdin.json"
    (tmp_path / "inspect.json").write_text(inspect)
    (tmp_path / "answer").write_text(answer)
    stubs = {
        "docker": f"""#!/bin/bash
case "$*" in
    "ps -q --filter network=app-network") echo c1; echo c2 ;;
    "inspect c1 c2") cat {tmp_path}/inspect.json ;;
    "exec "*) echo "$@" > {tmp_path}/exec-args; cat > {received}; cat {tmp_path}/answer
          grep -q '^[a-z]* [0-9]' {tmp_path}/answer ;;
esac
""",
        "curl": f"#!/bin/bash\nprintf {http}\n",
    }
    for name, body in stubs.items():
        (tmp_path / name).write_text(body)
        (tmp_path / name).chmod(0o755)
    script = render_uptime_kuma_hook(
        _make_config(admin_username="o'brien", kuma_admin_password="kuma-pass"), _make_env()
    )
    done = subprocess.run(
        ["bash", "-c", "set -u\n" + script.replace("-lt 120", "-lt 1")],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
    )
    return done, received


_needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")


@_needs_jq
def test_uptime_kuma_hook_sends_the_account_and_the_ports_to_watch(tmp_path: Path) -> None:
    done, received = _run_kuma_hook(tmp_path, "created 1\n")
    assert "RESULT hook=uptime-kuma status=configured" in done.stdout
    assert "1 monitors added" in done.stdout
    assert json.loads(received.read_text()) == {
        "username": "o'brien",
        "password": "kuma-pass",
        "targets": [
            {"host": "postgres", "port": 5432, "probe": True},
            {"host": "web", "port": 9000, "probe": False},
        ],
    }
    assert "kuma-pass" not in (tmp_path / "exec-args").read_text()
    assert "kuma-pass" not in done.stdout + done.stderr


@_needs_jq
@pytest.mark.parametrize(
    ("answer", "status", "said"),
    [
        ("exists 2", "already-configured", "2 monitors added"),
        ("foreign 0", "already-configured", "admin login was changed"),
        ("monitor-refused", "failed", "setup failed: monitor-refused"),
        ("", "failed", "setup failed: (no output)"),
    ],
)
def test_uptime_kuma_hook_reports_what_the_container_answered(
    tmp_path: Path, answer: str, status: str, said: str
) -> None:
    done, _ = _run_kuma_hook(tmp_path, answer)
    assert f"RESULT hook=uptime-kuma status={status}\n" in done.stdout
    assert said in done.stdout + done.stderr


@_needs_jq
def test_uptime_kuma_hook_stops_when_it_cannot_list_the_services(tmp_path: Path) -> None:
    done, received = _run_kuma_hook(tmp_path, "created 0", inspect="not json")
    assert "RESULT hook=uptime-kuma status=failed" in done.stdout
    assert not received.exists()


def test_uptime_kuma_hook_waits_for_the_server(tmp_path: Path) -> None:
    done, received = _run_kuma_hook(tmp_path, "created 0", http="000")
    assert "RESULT hook=uptime-kuma status=skipped-not-ready" in done.stdout
    assert not received.exists()


def test_uptime_kuma_hook_without_a_password_is_skipped() -> None:
    script = render_uptime_kuma_hook(_make_config(kuma_admin_password=""), _make_env())
    assert script == 'echo "RESULT hook=uptime-kuma status=skipped-not-ready"\n'


# Stands in for the server behind socket.io-client: answers from `state` and
# writes down every event it was sent.
_FAKE_SOCKET_IO = """
const fs = require("fs"), path = require("path"), { EventEmitter } = require("events");
const state = JSON.parse(fs.readFileSync(path.join(__dirname, "../../state.json")));
exports.io = () => {
  const socket = new EventEmitter(), receive = socket.emit.bind(socket);
  socket.emit = (event, ...args) => {
    const answer = args.pop();
    fs.appendFileSync(path.join(__dirname, "../../events"), JSON.stringify([event, ...args]) + "\\n");
    if (event === "needSetup") return answer(state.fresh);
    const ok = !(state.refuse || []).includes(event);
    if (event === "login" && ok) receive("monitorList", state.monitors || {});
    answer({ ok });
  };
  setImmediate(() => receive(state.down ? "connect_error" : "connect"));
  return socket;
};
"""


def _run_kuma_setup(
    tmp_path: Path, targets: list[dict[str, Any]], **state: Any
) -> tuple[str, int, list[list[Any]]]:
    """Run the setup script in Node against the fake server."""
    module = tmp_path / "node_modules" / "socket.io-client"
    module.mkdir(parents=True)
    (module / "index.js").write_text(_FAKE_SOCKET_IO)
    (tmp_path / "state.json").write_text(json.dumps(state))
    done = subprocess.run(
        ["node", "-e", _UPTIME_KUMA_SETUP_JS],
        input=json.dumps({"username": "admin", "password": "kuma-pass", "targets": targets}),
        capture_output=True,
        text=True,
        timeout=30,
        cwd=tmp_path,
    )
    log = tmp_path / "events"
    events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return done.stdout.strip(), done.returncode, events


_needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
_WEB = {"host": "web", "port": 9000, "probe": False}


@_needs_node
def test_uptime_kuma_setup_creates_the_account_and_the_monitors(tmp_path: Path) -> None:
    with socket.create_server(("127.0.0.1", 0)) as used, socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))  # not listening, so a connection is refused
        targets = [_WEB] + [
            {"host": "127.0.0.1", "port": s.getsockname()[1], "probe": True} for s in (used, unused)
        ]
        said, code, events = _run_kuma_setup(tmp_path, targets, fresh=True)
        answering = used.getsockname()[1]
    assert (said, code) == ("created 2", 0)
    assert [event[0] for event in events] == ["needSetup", "setup", "login", "add", "add"]
    assert events[1][1:] == ["admin", "kuma-pass"]
    assert events[2][1] == {"username": "admin", "password": "kuma-pass", "token": ""}
    monitors = [event[1] for event in events[3:]]
    assert [(m["type"], m["name"], m["hostname"], m["port"]) for m in monitors] == [
        ("port", "web:9000", "web", 9000),
        ("port", f"127.0.0.1:{answering}", "127.0.0.1", answering),
    ]


@_needs_node
def test_uptime_kuma_setup_adds_only_what_is_missing(tmp_path: Path) -> None:
    targets = [_WEB, {**_WEB, "host": "late"}]
    said, code, events = _run_kuma_setup(
        tmp_path, targets, fresh=False, monitors={"1": {"name": "web:9000"}}
    )
    assert (said, code) == ("exists 1", 0)
    assert [event[0] for event in events] == ["needSetup", "login", "add"]
    assert events[2][1]["name"] == "late:9000"


@_needs_node
@pytest.mark.parametrize(
    ("state", "said", "code"),
    [
        ({"fresh": False, "refuse": ["login"]}, "foreign 0", 0),
        ({"fresh": True, "refuse": ["login"]}, "login-refused", 1),
        ({"fresh": True, "refuse": ["setup"]}, "setup-refused", 1),
        ({"fresh": True, "refuse": ["add"]}, "monitor-refused", 1),
        ({"down": True}, "unreachable", 1),
    ],
)
def test_uptime_kuma_setup_says_what_was_refused(
    tmp_path: Path, state: dict[str, Any], said: str, code: int
) -> None:
    assert _run_kuma_setup(tmp_path, [_WEB], **state)[:2] == (said, code)


def test_uptime_kuma_setup_script_survives_its_shell_quoting() -> None:
    """It is passed as one single-quoted argument."""
    assert "'" not in _UPTIME_KUMA_SETUP_JS


def test_uptime_kuma_starts_without_asking_for_a_database() -> None:
    """Without it, version 2 serves no Socket.io and the setup cannot run (#145)."""
    compose = yaml.safe_load(
        (Path(__file__).parents[2] / "stacks/uptime-kuma/docker-compose.yml").read_text()
    )
    environment = compose["services"]["uptime-kuma"]["environment"]
    assert environment["UPTIME_KUMA_DB_TYPE"] == "sqlite"


def test_render_garage_hook_basic() -> None:
    script = render_garage_hook(_make_config(), _make_env())
    assert "garage_hook()" in script
    # Three-step layout setup
    assert "/garage layout show" in script
    assert "/garage layout assign -z dc1 -c 100G" in script
    assert "/garage layout apply --version 1" in script
    assert "/garage key create nexus-garage-key" in script


def test_render_garage_hook_idempotency_branches() -> None:
    """Already-configured (any node has a role) → already-configured;
    fresh layout → configured; node-id missing → failed."""
    script = render_garage_hook(_make_config(), _make_env())
    assert "RESULT hook=garage status=already-configured" in script
    assert "RESULT hook=garage status=configured" in script
    assert "RESULT hook=garage status=failed" in script


def test_render_garage_hook_layout_show_failure_reports_failed() -> None:
    """R-exit-status: layout-show exit status is captured separately
    so a Docker-daemon / container-missing failure reports `failed`,
    not false-positive `already-configured`. The naive `|| echo ""`
    pattern an earlier implementation used here silently swallowed
    real failures and is explicitly avoided."""
    script = render_garage_hook(_make_config(), _make_env())
    # LAYOUT_RC captured separately, gated before the grep
    assert "LAYOUT_RC=0" in script
    assert "|| LAYOUT_RC=$?" in script
    assert 'if [ "$LAYOUT_RC" -ne 0 ]' in script


def test_render_garage_hook_key_create_failure_reports_failed() -> None:
    """R-exit-status: key-create's exit status is also captured.
    Garage `key create` is idempotent (returns the existing key
    on re-run), so success doesn't prove fresh-create — but a
    non-zero exit DOES prove a real failure (daemon down /
    container missing) and must surface as `failed` rather than
    silent `configured`. Same class as the layout-show fix."""
    script = render_garage_hook(_make_config(), _make_env())
    assert "KEY_RC=0" in script
    assert "|| KEY_RC=$?" in script
    assert 'if [ "$KEY_RC" -ne 0 ]' in script


def test_render_garage_hook_validates_node_id_as_64_hex() -> None:
    """R-validate: node-id length and charset are checked before use."""
    script = render_garage_hook(_make_config(), _make_env())
    assert "${#FULL_NODE_ID} -ne 64" in script
    assert "[0-9a-fA-F]{64}" in script


def test_render_wikijs_hook_basic() -> None:
    script = render_wikijs_hook(_make_config(), _make_env())
    assert "wikijs_hook()" in script
    assert "/graphql" in script
    assert "mutation ($input: SetupInput!)" in script
    assert "siteUrl: env.NEXUS_U" in script


def test_render_wikijs_hook_skips_when_password_empty() -> None:
    config = _make_config(wikijs_admin_password="")
    script = render_wikijs_hook(config, _make_env())
    assert "wikijs_hook()" not in script
    assert "RESULT hook=wikijs status=skipped-not-ready" in script


def test_render_wikijs_hook_skips_when_email_empty() -> None:
    """Email comes from forgejo_user_email or admin_email — both empty → skip."""
    env = BootstrapEnv(domain="example.com")  # no admin_email, no forgejo_user_email
    script = render_wikijs_hook(_make_config(), env)
    assert "RESULT hook=wikijs status=skipped-not-ready" in script


def test_render_wikijs_hook_prefers_forgejo_user_email_over_admin_email() -> None:
    """When both are set, forgejo_user_email wins (single-address user
    identity). Use disjoint email values so the check is unambiguous —
    shlex.quote('admin@example.com') returns the bare string (no
    shell-special chars), so the previous assertion
    'NEXUS_E=...admin@example.com... not in script' would have passed
    even if the hook had buggily used admin_email (it would have been
    embedded as NEXUS_E=admin@example.com without quotes). Using a
    distinctive admin-only token here avoids that false-positive."""
    env = BootstrapEnv(
        domain="example.com",
        admin_email="admin-should-not-appear@example.org",
        forgejo_user_email="user@example.com",
    )
    script = render_wikijs_hook(_make_config(), env)
    assert "user@example.com" in script
    # The admin email's distinctive prefix MUST NOT appear anywhere
    # in the rendered script — pins both the forgejo-user-wins choice
    # AND defends against shlex.quote rendering ambiguities.
    assert "admin-should-not-appear" not in script


def test_render_wikijs_hook_password_via_env_var_not_argv() -> None:
    """R-secret: GraphQL body builds via NEXUS_P=… jq -n env, not --arg."""
    script = render_wikijs_hook(_make_config(), _make_env())
    assert "NEXUS_P=" in script
    # No --arg pass-through (would land password in jq's argv)
    assert "--arg pass" not in script


def test_render_dify_hook_basic() -> None:
    script = render_dify_hook(_make_config(), _make_env())
    assert "dify_hook()" in script
    assert "/console/api/init" in script
    assert "/console/api/setup" in script
    # Cookie jar tmpfile
    assert "DIFY_COOKIES=$(mktemp)" in script
    assert 'chmod 600 "$DIFY_COOKIES"' in script


def test_render_dify_hook_skips_when_password_empty() -> None:
    config = _make_config(dify_admin_password="")
    script = render_dify_hook(config, _make_env())
    assert "RESULT hook=dify status=skipped-not-ready" in script
    assert "dify_hook()" not in script


def test_render_dify_hook_already_configured_via_setup_check() -> None:
    """R-idempotent: pre-check `/setup` → already-configured if step finished."""
    script = render_dify_hook(_make_config(), _make_env())
    assert '"step":"finished"' in script
    assert "RESULT hook=dify status=already-configured" in script


def test_render_dify_hook_handles_307_redirect_in_readiness() -> None:
    """Dify's redirect-to-/install pattern (HTTP 307) counts as ready."""
    script = render_dify_hook(_make_config(), _make_env())
    assert "200|302|307)" in script


def test_render_dify_hook_password_via_env_var_not_argv() -> None:
    script = render_dify_hook(_make_config(), _make_env())
    # Init body and setup body both use NEXUS_P= env-var
    assert "NEXUS_P=" in script
    assert "--arg password" not in script


def test_render_dify_hook_cookie_trap_on_return() -> None:
    """R-tmpfile-cleanup: cookie jar removed on function-scoped RETURN
    trap, AND the trap is explicitly cleared via 'trap - RETURN'
    before EVERY function-return path (success AND init-failure
    early-exit) so it doesn't leak across hooks. Same pattern as
    LakeFS / OpenMetadata. The orchestrator runs all hooks in one
    shell with 'set -u'; a leaked RETURN trap referencing
    DIFY_COOKIES would trip set -u on a later hook."""
    script = render_dify_hook(_make_config(), _make_env())
    assert "trap 'rm -f \"$DIFY_COOKIES\"' RETURN" in script
    # Cleanup + trap-reset must appear at least TWICE: once on the
    # success path (after the setup POST) and once on the init-
    # failure early-exit path. R7 caught the missing one on the
    # init-failure path.
    assert script.count('rm -f "$DIFY_COOKIES"') >= 2
    assert script.count("trap - RETURN") >= 2


def test_render_windmill_hook_basic() -> None:
    script = render_windmill_hook(_make_config(), _make_env())
    assert "windmill_hook()" in script
    # All 4 legacy steps present
    assert "/api/users/create" in script
    assert "/api/workspaces/create" in script
    assert "/api/users/setpassword" in script
    # Workspace name must be "nexus" for stability across migration
    assert 'id: "nexus"' in script


def test_render_windmill_hook_pins_host_port_8200() -> None:
    """R-port: Windmill compose maps 8200:8000. Hook MUST hit
    localhost:8200 from the SSH host, not the in-container port 8000.
    Pinned to catch port-mapping drift if the compose file changes."""
    script = render_windmill_hook(_make_config(), _make_env())
    assert "localhost:8200" in script
    assert "localhost:8000" not in script


def test_render_windmill_hook_skips_when_any_required_field_empty() -> None:
    """Skip when any of secret/admin_password/admin_email is empty —
    the legacy gate required all 3."""
    for kw in (
        {"windmill_superadmin_secret": ""},
        {"windmill_admin_password": ""},
    ):
        config = _make_config(**kw)
        script = render_windmill_hook(config, _make_env())
        assert "RESULT hook=windmill status=skipped-not-ready" in script
        assert "windmill_hook()" not in script
    # admin_email empty
    env = BootstrapEnv(domain="example.com")
    script = render_windmill_hook(_make_config(), env)
    assert "RESULT hook=windmill status=skipped-not-ready" in script


def test_render_windmill_hook_creates_admin_user() -> None:
    """Step 1: legacy creates super_admin=true user for ADMIN_EMAIL."""
    script = render_windmill_hook(_make_config(), _make_env())
    assert "super_admin: true" in script
    # Email goes via env-var to jq, not --arg
    assert "NEXUS_E=" in script


def test_render_windmill_hook_creates_regular_user_when_forgejo_user_email_differs() -> None:
    """Step 2: legacy conditionally creates super_admin=false user
    for FORGEJO_USER_EMAIL when it differs from ADMIN_EMAIL."""
    script = render_windmill_hook(_make_config(), _make_env())
    assert "super_admin: false" in script
    assert "FORGEJO_UE=" in script
    # Conditional gate
    assert '[ -n "$FORGEJO_UE" ]' in script


def test_render_windmill_hook_secures_default_admin_account() -> None:
    """R-security (Step 4): MUST rotate admin@windmill.dev password
    away from the long-lived WINDMILL_SUPERADMIN_SECRET. Without
    this, anyone with the secret could log in as the default admin.

    Plus: rotation HTTP status must be CHECKED, not silenced. A
    failed rotation (wrong secret, API error) must surface as
    'failed' with a stderr warning, not silently report 'configured'
    while the default admin stays usable."""
    script = render_windmill_hook(_make_config(), _make_env())
    assert "openssl rand -base64 32" in script
    assert "/api/users/setpassword" in script
    # Status capture (NOT silenced)
    assert "DEFPW_STATUS=" in script
    assert "200|204)" in script  # success branch
    # Failure path: warns AND aborts to 'failed'
    assert "default-admin password rotation returned HTTP" in script
    assert "may still be usable with the superadmin secret" in script


def test_render_windmill_hook_bearer_via_curl_config_not_argv() -> None:
    """R-secret-transport: WINDMILL_SUPERADMIN_SECRET reaches curl
    via mode-600 --config tmpfile (RETURN trap), NOT via -H argv.
    Plus: the RETURN trap is explicitly cleared before function-
    return so it doesn't leak across hooks (orchestrator runs all
    hooks in one shell with set -u)."""
    script = render_windmill_hook(_make_config(), _make_env())
    assert "WM_CFG=$(mktemp)" in script
    assert 'chmod 600 "$WM_CFG"' in script
    assert "trap 'rm -f \"$WM_CFG\"' RETURN" in script
    # Explicit cleanup + trap reset before exit
    assert 'rm -f "$WM_CFG"' in script
    assert "trap - RETURN" in script
    # No -H "Authorization: Bearer" argv
    assert '-H "Authorization' not in script
    assert "-H 'Authorization" not in script


def test_render_windmill_hook_secret_via_env_var_not_argv() -> None:
    """jq calls receive secrets via NEXUS_E / NEXUS_P / NEXUS_RP env vars."""
    script = render_windmill_hook(_make_config(), _make_env())
    assert "NEXUS_P=" in script
    assert "--arg password" not in script
    assert "--arg email" not in script


def test_render_windmill_hook_workspace_response_dispatch() -> None:
    """Workspace-create body \"nexus\" / 'created' → configured;
    'already exists' → already-configured; else → failed."""
    script = render_windmill_hook(_make_config(), _make_env())
    assert "RESULT hook=windmill status=configured" in script
    assert "RESULT hook=windmill status=already-configured" in script
    assert "RESULT hook=windmill status=failed" in script


def test_render_sftpgo_hook_basic() -> None:
    script = render_sftpgo_hook(_make_config(), _make_env())
    assert "sftpgo_hook()" in script
    # Two-stage readiness probe
    assert "/healthz" in script
    assert "/api/v2/token" in script
    assert "/api/v2/folders" in script
    assert "/api/v2/users" in script


def test_render_sftpgo_hook_skips_when_admin_or_user_pass_empty() -> None:
    for kw in ({"sftpgo_admin_password": ""}, {"sftpgo_user_password": ""}):
        config = _make_config(**kw)
        script = render_sftpgo_hook(config, _make_env())
        assert "RESULT hook=sftpgo status=skipped-not-ready" in script
        assert "sftpgo_hook()" not in script


def test_render_sftpgo_hook_skips_with_warning_when_r2_missing() -> None:
    """R2 creds drive the default-user vfs; missing → warn-and-skip."""
    config = _make_config(r2_data_bucket="")
    script = render_sftpgo_hook(config, _make_env())
    assert "RESULT hook=sftpgo status=skipped-not-ready" in script
    assert "R2 datalake credentials missing" in script


def test_render_sftpgo_hook_dir_prep_inside_container() -> None:
    """Pre-creates home_dir + folder mapped_path; chown 1000:1000."""
    script = render_sftpgo_hook(_make_config(), _make_env())
    assert "mkdir -p /var/lib/sftpgo/users/nexus-default" in script
    assert "chown -R 1000:1000 /var/lib/sftpgo/users /var/lib/sftpgo/folders" in script


def test_render_sftpgo_hook_hetzner_folder_gated_on_all_5_fields() -> None:
    """Hetzner virtual folder gated on all 5 HZ_* fields (bucket + server
    + region + access_key + secret_key). A 3-field gate would attempt
    the POST with empty creds and fail."""
    script = render_sftpgo_hook(_make_config(), _make_env())
    for var in (
        "SFTPGO_HZ_BUCKET",
        "SFTPGO_HZ_SERVER",
        "SFTPGO_HZ_REGION",
        "SFTPGO_HZ_AK_B64",
        "SFTPGO_HZ_SK_B64",
    ):
        assert f'[ -n "${var}" ]' in script, f"missing {var} guard"
    # Both vfolder JSON variants present (one with hetzner_s3, one without)
    assert '"name":"cloudflare_r2"' in script
    assert '"name":"hetzner_s3"' in script


def test_render_sftpgo_hook_status_dispatch() -> None:
    """201 → configured; 400/409 → already-configured; else → failed."""
    script = render_sftpgo_hook(_make_config(), _make_env())
    # Final user POST status-code case
    assert "201)" in script
    assert "400|409)" in script
    assert "RESULT hook=sftpgo status=failed" in script


def test_render_sftpgo_hook_secrets_via_base64_env_not_argv() -> None:
    """R-secret-transport: all 4 secrets (admin, user, R2 access/secret)
    flow through ``printf '%s' <quoted> | base64`` (printf is a bash
    builtin → no fork-exec → no `ps` exposure on the runner side),
    then are decoded remote-side from env vars. They MUST NOT reach
    jq via ``--arg`` or curl via ``-H`` argv.
    """
    config = _make_config(
        sftpgo_admin_password="ADM-SECRET-XYZ",
        sftpgo_user_password="USR-SECRET-XYZ",
        r2_data_secret_key="R2-SECRET-XYZ",
    )
    script = render_sftpgo_hook(config, _make_env())
    # Each secret reaches base64 via a printf-builtin pipe (printf
    # is a bash builtin → no fork-exec → no `ps` exposure on the
    # runner side). shlex.quote may render the value bare or
    # single-quoted depending on the chars; both forms reach printf.
    for secret in ("ADM-SECRET-XYZ", "USR-SECRET-XYZ", "R2-SECRET-XYZ"):
        # Match either bare or single-quoted form
        assert (
            f"printf '%s' {secret} | base64" in script
            or f"printf '%s' '{secret}' | base64" in script
        ), f"secret {secret!r} not piped to base64 via printf-builtin"
    # No --arg to jq (would land secrets in jq's argv)
    assert "--arg pass" not in script
    assert "--arg secret" not in script
    # No -H Authorization argv (we use mode-600 curl --config tmpfile instead)
    assert '-H "Authorization' not in script
    assert "-H 'Authorization" not in script


def test_render_pg_ducklake_hook_basic() -> None:
    """pg-ducklake re-apply hook: pg_isready probe + psql -f exec."""
    script = render_pg_ducklake_hook(_make_config(), _make_env())
    assert "pg_ducklake_hook()" in script
    # Two-stage: readiness probe then exec
    assert "pg_isready -U nexus-pgducklake -d ducklake" in script
    assert "/docker-entrypoint-initdb.d/00-ducklake-bootstrap.sql" in script
    assert "psql -U nexus-pgducklake -d ducklake" in script


def test_render_pg_ducklake_hook_status_dispatch() -> None:
    """Three branches: skipped-not-ready / configured / failed."""
    script = render_pg_ducklake_hook(_make_config(), _make_env())
    assert "RESULT hook=pg-ducklake status=skipped-not-ready" in script
    assert "RESULT hook=pg-ducklake status=configured" in script
    assert "RESULT hook=pg-ducklake status=failed" in script


def test_render_pg_ducklake_hook_uses_wall_clock_bound_for_readiness() -> None:
    """R-bounded-wait: 30s wall-clock cap (NOT iteration-counted), so a
    stalled pg_isready can't blow the wait past the documented timeout."""
    script = render_pg_ducklake_hook(_make_config(), _make_env())
    assert 'while [ "$SECONDS" -lt 30 ]' in script


# ---------------------------------------------------------------------------
# Round-tagged invariants on the rendered bash
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "renderer",
    [
        render_portainer_hook,
        render_n8n_hook,
        render_metabase_hook,
        render_lakefs_hook,
        render_openmetadata_hook,
    ],
)
def test_round_8_per_hook_emits_exactly_one_result_line(renderer: Any) -> None:
    """R8 — every hook function emits exactly one ``RESULT hook=…`` line per branch.

    Static check via grep: each renderer's output must contain at
    least one ``echo "RESULT hook=`` line. The exec'd version below
    pins the runtime invariant (exactly one per execution).
    """
    script = renderer(_make_config(), _make_env())
    assert "RESULT hook=" in script


def test_round_1_set_minus_u_at_top_no_set_e() -> None:
    """R1 — orchestrator script uses ``set -u`` (NOT ``set -e``).

    Subtle but critical: ``set -e`` would abort the orchestrator on
    the first hook that returns non-zero from a curl pipe, and we
    want hook failures to be reported via RESULT lines without
    cross-contaminating the rest. The per-hook bodies still use
    ``|| true`` and explicit branches to control flow.
    """
    script = render_remote_script(
        config=_make_config(), env=_make_env(), enabled_hooks=["portainer"]
    )
    assert script.startswith("set -u")
    # No `set -e` in the orchestrator (R6 corollary)
    assert "set -e" not in script.splitlines()[0]


def test_round_2_per_spec_healthcheck_timeouts() -> None:
    """R2 — each hook has its own healthcheck timeout, NOT a global default.

    Pin the timeouts so a future contributor doesn't accidentally
    unify them and break Metabase (Java app, 120s), OpenMetadata
    (180s, slow boot), or Superset (300s = 5min, db upgrade + init).
    """
    timeouts = {
        # 2.2b — REST hooks
        "portainer": 5,
        "n8n": 60,
        "metabase": 120,
        "lakefs": 60,
        "openmetadata": 180,
        # 2.2c — docker-exec hooks
        "redpanda": 60,
        "superset": 300,
    }
    renderers = {
        "portainer": render_portainer_hook,
        "n8n": render_n8n_hook,
        "metabase": render_metabase_hook,
        "lakefs": render_lakefs_hook,
        "openmetadata": render_openmetadata_hook,
        "redpanda": render_redpanda_hook,
        "superset": render_superset_hook,
    }
    for hook_name, expected_timeout in timeouts.items():
        script = renderers[hook_name](_make_config(), _make_env())
        # Look for the human-readable warning that names the timeout.
        # Superset's warning uses '5min' instead of '300s' for readability.
        if hook_name == "superset":
            assert "after 5min" in script, "Expected '5min' in superset script"
        else:
            assert f"after {expected_timeout}s" in script, (
                f"Expected '{expected_timeout}s' in {hook_name} script"
            )


@pytest.mark.parametrize(
    ("renderer", "canary_field", "canary_value"),
    [
        # Each hook is tested with a unique canary substituted for the
        # credential field that's most likely to land in argv.
        # 2.2b — REST hooks
        (render_portainer_hook, "portainer_admin_password", "PORTAINER-CANARY-X1Y2"),
        (render_n8n_hook, "n8n_admin_password", "N8N-CANARY-X1Y2"),
        (render_metabase_hook, "metabase_admin_password", "METABASE-CANARY-X1Y2"),
        (render_lakefs_hook, "lakefs_admin_secret_key", "LAKEFS-SECRET-CANARY-X1Y2"),
        (render_openmetadata_hook, "openmetadata_admin_password", "OM-CANARY-X1Y2"),
        # 2.2c — docker-exec hooks. Same R4 invariant via stdin pipe.
        (render_redpanda_hook, "redpanda_admin_password", "RP-CANARY-X1Y2"),
        (render_superset_hook, "superset_admin_password", "SU-CANARY-X1Y2"),
    ],
)
def test_no_credential_leaks_into_subprocess_argv_per_hook(
    renderer: Any, canary_field: str, canary_value: str
) -> None:
    """R4 (per-hook generalisation): no credential ever lands on a line
    that invokes a non-builtin subprocess (``curl``, ``jq``, ``docker``)
    — all leak via ``ps`` on the remote host.

    Round-2 PR #514: caught Portainer + n8n curl-argv leaks.
    Round-5 PR #514: caught the SAME class on jq's argv (``jq -n
    --arg pw <secret>`` puts secret in jq's argv).
    docker-exec hooks add a third leak surface (``docker exec -e
    VAR=value`` or ``docker exec ... cmd $secret``).

    Bash builtins (printf, env-var assignments via ``VAR=value cmd``)
    don't fork — values can safely appear on those lines without
    reaching ``ps``.

    Scope of THIS test: ``curl``, ``jq``, ``docker``. Other forking
    commands the rendered scripts use (``base64``, ``tr``, ``mktemp``,
    ``chmod``) all read from stdin or operate on tmpfile paths
    rather than taking secrets as positional args, so they're not
    on the leak-path here.
    """
    script = renderer(_make_config(**{canary_field: canary_value}), _make_env())
    assert canary_value in script, "Canary must appear somewhere in the script"
    for line in script.splitlines():
        # Skip lines that ONLY contain `VAR=value cmd ...` env-var
        # assignment for the next non-builtin (e.g. `NEXUS_P=secret jq -n`):
        # the value is set as an env var, NOT as positional argv.
        # We detect this pattern by checking whether the canary appears
        # before any forking-command token on the line.
        for forking_command in ("curl ", "curl\n", "jq ", "jq\n", "docker ", "docker\n"):
            if forking_command in line:
                idx_canary = line.find(canary_value)
                idx_cmd = line.find(forking_command)
                if idx_canary >= 0 and idx_canary > idx_cmd:
                    # Canary appears AFTER the command name → it's in
                    # positional argv → leak.
                    raise AssertionError(
                        f"Credential leaked into {forking_command.strip()!r} argv: {line!r}"
                    )


def test_round_4_setup_body_via_env_no_argv_leak() -> None:
    """R4 — admin password is injected to jq via env var (NOT --arg
    positional argv) and fed to curl via stdin (--data-binary @-),
    never via argv.

    Critical: a future bug that put the password into curl's OR
    jq's argv would leak it via `ps` on the remote host. We assert
    that:
      1. The password value appears in the rendered script (it's
         the value of an env-var assignment — that's expected and
         bash-safe; bash builtins / env-var-to-cmd assignments don't
         fork).
      2. The password value does NOT appear AFTER a forking-command
         token (curl, jq) on any line — meaning it's never in argv.

    The detailed cross-hook version of this check lives in
    ``test_no_credential_leaks_into_subprocess_argv_per_hook``;
    this test pins the Metabase-specific shape.
    """
    canary = "UNIQUE-METABASE-PWD-LEAK-CANARY"
    config = _make_config(metabase_admin_password=canary)
    script = render_metabase_hook(config, _make_env())
    assert canary in script, "Canary must appear (as env-var value)"
    # Canary must NOT appear AFTER curl/jq on any line (= not in argv)
    for line in script.splitlines():
        for cmd_token in ("curl ", "jq "):
            idx_cmd = line.find(cmd_token)
            idx_canary = line.find(canary)
            if idx_cmd >= 0 and idx_canary > idx_cmd:
                raise AssertionError(f"Password leaked into {cmd_token.strip()} argv: {line!r}")
    # And the rendered script uses --data-binary @- for the POST body
    assert "--data-binary @-" in script


def test_round_4_setup_body_built_correctly_against_rendered_script() -> None:
    """R4 exec — drive the ACTUAL rendered jq pipeline against a known
    config and assert the resulting JSON parses + has expected
    fields, even with shell-meta characters in the password.

    Earlier this test built a hand-coded jq snippet that was decoupled
    from the renderer — it could pass even if the real renderer drifted.
    Now we extract the BODY=$(...) line from the rendered script,
    execute it via bash -c, and parse the captured JSON. This pins
    the renderer's actual jq form against shell-meta-character
    payloads.
    """
    nasty_password = 'evil"$(date)`whoami`'
    config = _make_config(metabase_admin_password=nasty_password)
    full_script = render_metabase_hook(config, _make_env())
    # Extract the BODY=$(...) jq-build block from the rendered script.
    # It's a multi-line continuation: BODY=$(NEXUS_TOKEN=... NEXUS_E=...
    # NEXUS_P=... jq -n '{...}')
    lines = full_script.splitlines()
    body_start = next(i for i, line in enumerate(lines) if line.strip().startswith("BODY=$(NEXUS_"))
    body_end = body_start
    while not lines[body_end].rstrip().endswith(")"):
        body_end += 1
    body_lines = lines[body_start : body_end + 1]
    # The rendered version uses an implicit SETUP_TOKEN runtime-shell var
    # (captured from /api/session/properties); inject it explicitly.
    snippet = (
        "set -euo pipefail\nSETUP_TOKEN=tok123\n"
        + "\n".join(body_lines)
        + '\nprintf "%s" "$BODY"\n'
    )
    out = subprocess.run(["bash", "-c", snippet], capture_output=True, text=True, check=True).stdout
    parsed = json.loads(out)
    assert parsed["user"]["password"] == nasty_password
    assert parsed["token"] == "tok123"
    assert parsed["user"]["email"] == "ops@example.com"


def test_round_5_idempotent_skip_via_substring_match() -> None:
    """R5 — idempotent-skip detection per hook.

    Each hook has a distinct "already configured" signal. Pin them
    so refactors don't accidentally drop the check.
    """
    # Portainer: pre-check on GET /api/users/admin/check (204 = an
    # administrator exists), plus 409 from the init POST as a backstop.
    #
    # This assertion used to read `"already initialized" in portainer`,
    # commented "Portainer's API response substring". It was not one.
    # That text is the name of Portainer's Go identifier
    # (`errAdminAlreadyInitialized`); what the handler puts on the wire
    # is "An administrator user already exists". So the hook's
    # already-configured branch could never be reached, every re-run
    # reported `failed`, and this test pinned the broken string in
    # place — which is why it survived. Assert on the status codes: a
    # code is a contract, an error message is prose.
    portainer = render_portainer_hook(_make_config(), _make_env())
    assert "/api/users/admin/check" in portainer
    assert '"$ADMIN_CHECK" = "204"' in portainer
    assert "409)" in portainer
    assert "already initialized" not in portainer

    n8n = render_n8n_hook(_make_config(), _make_env())
    assert "showSetupOnFirstLoad" in n8n  # n8n's settings probe

    metabase = render_metabase_hook(_make_config(), _make_env())
    assert '"has-user-setup" == true' in metabase

    lakefs = render_lakefs_hook(_make_config(), _make_env())
    assert '"setup_complete":true' in lakefs

    om = render_openmetadata_hook(_make_config(), _make_env())
    # OpenMetadata: default login fails with invalid → already configured
    assert "invalid" in om
    assert "unauthorized" in om


def test_round_6_hook_failure_does_not_abort_orchestrator() -> None:
    """R6 — orchestrator does NOT use ``set -e``; one hook's failure
    cannot stop subsequent hooks. Pin via static check on the
    orchestrator preamble + by verifying every per-hook function
    uses ``return 0`` (NOT ``exit 1``) on bail-out paths.
    """
    script = render_remote_script(
        config=_make_config(),
        env=_make_env(),
        enabled_hooks=["portainer", "n8n", "metabase"],
    )
    # Orchestrator preamble: set -u only
    assert script.startswith("set -u")
    # No `exit 1` in any hook function (those would propagate)
    for line in script.splitlines():
        # Orchestrator-level exits are the issue; ignore subshell exits in jq etc.
        stripped = line.strip()
        assert "exit 1" not in stripped, (
            f"Hook bodies must use 'return 0' on bail-outs, not 'exit 1': {line!r}"
        )


def test_round_7_hook_execution_order_matches_enabled_arg() -> None:
    """R7 — orchestrator emits hooks in the caller-provided
    ``enabled_hooks`` argument order, NOT registry order.

    Operators rely on this for log debug + the integration with
    the caller's [7/7] sequence — the CLI passes the comma-list as
    typed, and the caller's $ENABLED_SERVICES is built from
    services.yaml in source order via tofu output.
    """
    script = render_remote_script(
        config=_make_config(),
        env=_make_env(),
        # Pass in reverse-registry order to verify caller-order wins
        enabled_hooks=["openmetadata", "portainer", "lakefs"],
    )
    # The order in which hook functions are called must follow the
    # `enabled_hooks` argument order (caller's responsibility to sort
    # if they want a different one). Verify by finding the *_hook
    # call lines and asserting they appear in the expected order.
    order = []
    for line in script.splitlines():
        m = re.match(r"^([a-z_]+)_hook$", line.strip())
        if m:
            order.append(m.group(1))
    assert order == ["openmetadata", "portainer", "lakefs"]


# ---------------------------------------------------------------------------
# render_remote_script — orchestrator behaviour
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "unsafe_name",
    [
        "$(rm -rf /)",
        "x; rm -rf /",
        "x`whoami`",
        "x|cat /etc/passwd",
        "x with space",
        "x'single'",
        'x"double"',
        "../etc/passwd",
        "x\\backslash",
        "",
    ],
)
def test_render_remote_script_drops_unsafe_hook_names(
    unsafe_name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round-4 finding: hook names with shell-meta chars must NOT be
    interpolated into the rendered bash. Each unsafe name is dropped
    with a stderr warning; the rendered script must NOT contain the
    unsafe substring at all (no echo, no comment, nothing).
    """
    script = render_remote_script(
        config=_make_config(),
        env=_make_env(),
        enabled_hooks=["portainer", unsafe_name],
    )
    # Unsafe name must NOT reach the rendered bash
    if unsafe_name:  # empty string isn't a substring of anything useful
        assert unsafe_name not in script
    # Portainer (the safe entry) still rendered
    assert "portainer_hook" in script
    # Stderr warning emitted
    captured = capsys.readouterr()
    assert "Dropped hook with unsafe name" in captured.err


def test_render_remote_script_unknown_hook_emits_skip() -> None:
    """An enabled service with no renderer → emit skip line so counts stay consistent."""
    script = render_remote_script(
        config=_make_config(),
        env=_make_env(),
        enabled_hooks=["portainer", "filestash"],  # filestash → 2.2c
    )
    assert "RESULT hook=filestash status=skipped-not-ready" in script
    # Portainer still runs
    assert "portainer_hook" in script


def test_render_remote_script_empty_list_yields_minimal_orchestrator() -> None:
    """Empty enabled list → just the orchestrator preamble, no hook calls."""
    script = render_remote_script(config=_make_config(), env=_make_env(), enabled_hooks=[])
    assert script.startswith("set -u")
    assert "_hook()" not in script


# ---------------------------------------------------------------------------
# parse_results
# ---------------------------------------------------------------------------


def test_parse_results_one_per_line() -> None:
    out = (
        "  ✓ portainer\n"
        "RESULT hook=portainer status=configured\n"
        "RESULT hook=n8n status=already-configured\n"
        "  ⚠ metabase not ready after 120s — skipping setup\n"
        "RESULT hook=metabase status=skipped-not-ready\n"
        "RESULT hook=openmetadata status=failed\n"
    )
    results = parse_results(out)
    assert results == (
        HookResult(name="portainer", status="configured"),
        HookResult(name="n8n", status="already-configured"),
        HookResult(name="metabase", status="skipped-not-ready"),
        HookResult(name="openmetadata", status="failed"),
    )


def test_parse_results_invalid_status_skipped() -> None:
    """Lines with invalid status values (typos, future statuses) are dropped."""
    out = "RESULT hook=foo status=configured\nRESULT hook=bar status=bogus-status"
    results = parse_results(out)
    assert results == (HookResult(name="foo", status="configured"),)


def test_parse_results_empty_input() -> None:
    assert parse_results("") == ()


# ---------------------------------------------------------------------------
# SetupResult counters
# ---------------------------------------------------------------------------


def test_setup_result_counters() -> None:
    r = SetupResult(
        hooks=(
            HookResult(name="a", status="configured"),
            HookResult(name="b", status="configured"),
            HookResult(name="c", status="already-configured"),
            HookResult(name="d", status="skipped-not-ready"),
            HookResult(name="e", status="failed"),
        )
    )
    assert r.configured == 2
    assert r.already_configured == 1
    assert r.skipped_not_ready == 1
    assert r.failed == 1
    assert r.is_success is False


def test_setup_result_empty_is_success() -> None:
    """Zero hooks = no failures = success."""
    assert SetupResult(hooks=()).is_success is True


def test_setup_result_names_the_degraded_hooks() -> None:
    """Counts alone cost a debugging cycle; the names were already here.

    ``failed=1`` over six enabled services means opening a second log
    to find out which one. Both degraded outcomes get named.
    """
    r = SetupResult(
        hooks=(
            HookResult(name="portainer", status="failed"),
            HookResult(name="n8n", status="configured"),
            HookResult(name="metabase", status="skipped-not-ready"),
            HookResult(name="lakefs", status="failed"),
        )
    )
    assert r.failed_hooks == ("portainer", "lakefs")
    assert r.skipped_not_ready_hooks == ("metabase",)


def test_setup_result_degraded_names_empty_when_all_fine() -> None:
    r = SetupResult(hooks=(HookResult(name="portainer", status="already-configured"),))
    assert r.failed_hooks == ()
    assert r.skipped_not_ready_hooks == ()


# ---------------------------------------------------------------------------
# run_admin_setups — orchestration
# ---------------------------------------------------------------------------


def _ok_runner(stdout: str) -> Any:
    def runner(_script: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout=stdout, stderr="")

    return runner


def test_run_admin_setups_filters_unknown_services() -> None:
    """Services without a renderer don't reach the remote script."""
    captured: dict[str, str] = {}

    def capture(script: str) -> subprocess.CompletedProcess[str]:
        captured["script"] = script
        return subprocess.CompletedProcess(
            args=["ssh"],
            returncode=0,
            stdout="RESULT hook=portainer status=configured",
            stderr="",
        )

    run_admin_setups(
        _make_config(),
        _make_env(),
        # forgejo + jupyter are not in any admin-setup registry
        # (forgejo uses its own dedicated module; jupyter has no admin hook)
        ["portainer", "forgejo", "jupyter"],
        script_runner=capture,
    )
    # forgejo + jupyter (not in any registry) must NOT reach the script
    assert "forgejo_hook" not in captured["script"]
    assert "jupyter_hook" not in captured["script"]
    assert "portainer_hook" in captured["script"]


def test_run_admin_setups_all_unknown_returns_empty_result() -> None:
    """If no enabled service has a renderer, we don't even invoke ssh."""
    runner_invoked = []

    def runner(_script: str) -> subprocess.CompletedProcess[str]:
        runner_invoked.append(True)
        return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="", stderr="")

    result = run_admin_setups(
        _make_config(),
        _make_env(),
        # neither forgejo nor jupyter are in any registry
        ["forgejo", "jupyter"],
        script_runner=runner,
    )
    assert result == SetupResult(hooks=())
    assert runner_invoked == []


def test_run_admin_setups_missing_result_line_counts_as_failed() -> None:
    """A hook that did NOT emit a RESULT line counts as failed
    (server-side ssh hung up mid-script, etc.)."""
    out = "RESULT hook=portainer status=configured\n"  # n8n missing
    result = run_admin_setups(
        _make_config(),
        _make_env(),
        ["portainer", "n8n"],
        script_runner=_ok_runner(out),
    )
    by_name = {h.name: h.status for h in result.hooks}
    assert by_name["portainer"] == "configured"
    assert by_name["n8n"] == "failed"


def test_run_admin_setups_forwards_remote_warnings_to_local_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Modul-1.2 Round-4 lesson: ⚠ warnings reach local stderr."""
    out = (
        "  ⚠ metabase not ready after 120s — skipping setup\n"
        "RESULT hook=metabase status=skipped-not-ready\n"
    )
    run_admin_setups(_make_config(), _make_env(), ["metabase"], script_runner=_ok_runner(out))
    captured = capsys.readouterr()
    assert "metabase not ready after 120s" in captured.err
    # RESULT line is wire-format, must NOT pollute stderr
    assert "RESULT hook=metabase" not in captured.err


# ---------------------------------------------------------------------------
# CLI integration — direct _services_configure unit tests with monkeypatch
# (subprocess CLI tests covered via _run_cli below for arg-parsing cases)
# ---------------------------------------------------------------------------


def _run_cli(
    args: list[str],
    *,
    stdin: str = "{}",
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    proc = subprocess.run(
        [sys.executable, "-m", "nexus_deploy", "services", *args],
        capture_output=True,
        text=True,
        env=full_env,
        input=stdin,
    )
    return proc.returncode, proc.stdout, proc.stderr


def test_cli_services_missing_subcommand_returns_2() -> None:
    rc, _, err = _run_cli([])
    assert rc == 2
    assert "only 'configure'" in err


def test_cli_services_configure_missing_enabled_returns_2() -> None:
    rc, _, err = _run_cli(["configure"])
    assert rc == 2
    assert "--enabled" in err


def test_cli_services_configure_empty_enabled_returns_zero() -> None:
    rc, out, _ = _run_cli(["configure", "--enabled", ""])
    assert rc == 0
    assert "nothing to do" in out


def test_cli_services_configure_unknown_arg_returns_2() -> None:
    rc, _, err = _run_cli(["configure", "--enabled", "portainer", "--bogus"])
    assert rc == 2
    assert "unknown arg" in err


def test_cli_services_configure_subcommand_typo_returns_2() -> None:
    """`services up`, `services down` etc. all rejected."""
    rc, _, err = _run_cli(["up", "--enabled", "x"])
    assert rc == 2
    assert "only 'configure'" in err


# CLI rc-mapping unit tests via monkeypatch (avoid spinning subprocesses for
# the rc=0/1/2 contract — same pattern as test_compose_runner.py).


@pytest.mark.parametrize(
    ("hooks", "expected_rc"),
    [
        # All success
        (
            (
                HookResult(name="portainer", status="configured"),
                HookResult(name="n8n", status="already-configured"),
            ),
            0,
        ),
        # Empty
        ((), 0),
        # Partial: some success, some failed → rc=1
        (
            (
                HookResult(name="portainer", status="configured"),
                HookResult(name="metabase", status="failed"),
            ),
            1,
        ),
        # All failed → rc=2 (orchestrator should abort)
        ((HookResult(name="portainer", status="failed"),), 2),
        # Skipped-not-ready alone is success (no failures)
        ((HookResult(name="portainer", status="skipped-not-ready"),), 0),
    ],
)
def test_services_configure_cli_rc_mapping(
    monkeypatch: pytest.MonkeyPatch,
    hooks: tuple[HookResult, ...],
    expected_rc: int,
) -> None:
    """Verify the rc=0/1/2 contract via direct `_services_configure` call."""
    from nexus_deploy.__main__ import _services_configure

    def fake_run(_config: Any, _env: Any, _enabled: list[str]) -> SetupResult:
        return SetupResult(hooks=hooks)

    monkeypatch.setattr("nexus_deploy.__main__.run_admin_setups", fake_run)
    monkeypatch.setattr("sys.stdin.read", lambda: "{}")
    rc = _services_configure(["configure", "--enabled", "portainer"])
    assert rc == expected_rc


def test_services_configure_cli_rc2_on_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Programming errors → rc=2; secret-bearing message NEVER printed."""
    from nexus_deploy.__main__ import _services_configure

    def boom(_c: Any, _e: Any, _en: list[str]) -> SetupResult:
        raise RuntimeError("secret-bearing-message-NEVER-print")

    monkeypatch.setattr("nexus_deploy.__main__.run_admin_setups", boom)
    monkeypatch.setattr("sys.stdin.read", lambda: "{}")
    rc = _services_configure(["configure", "--enabled", "portainer"])
    assert rc == 2
    captured = capsys.readouterr()
    assert "RuntimeError" in captured.err
    assert "secret-bearing-message-NEVER-print" not in captured.err


def test_services_configure_cli_rc2_on_transport_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ssh/rsync failure → rc=2. exc.cmd must NOT leak to stderr."""
    from nexus_deploy.__main__ import _services_configure

    def boom(_c: Any, _e: Any, _en: list[str]) -> SetupResult:
        raise subprocess.CalledProcessError(255, ["ssh", "with-secret-arg"])

    monkeypatch.setattr("nexus_deploy.__main__.run_admin_setups", boom)
    monkeypatch.setattr("sys.stdin.read", lambda: "{}")
    rc = _services_configure(["configure", "--enabled", "portainer"])
    assert rc == 2
    captured = capsys.readouterr()
    assert "transport failure" in captured.err
    assert "with-secret-arg" not in captured.err


# ---------------------------------------------------------------------------
# Filestash (Python-side JSON mutation)
# ---------------------------------------------------------------------------


def _config_no_s3() -> NexusConfig:
    return NexusConfig.from_secrets_json("{}")


def _config_with_r2() -> NexusConfig:
    return NexusConfig.from_secrets_json(
        json.dumps(
            {
                "r2_data_endpoint": "https://r2.example.com",
                "r2_data_access_key": "r2-fake-access",
                "r2_data_secret_key": "r2-fake-secret",
                "r2_data_bucket": "datalake",
            }
        )
    )


def _config_with_hetzner() -> NexusConfig:
    return NexusConfig.from_secrets_json(
        json.dumps(
            {
                "hetzner_s3_server": "hetzner-s3-fake-host",
                "hetzner_s3_region": "fsn1",
                "hetzner_s3_access_key": "hz-fake-access",
                "hetzner_s3_secret_key": "hz-fake-secret",
                "hetzner_s3_bucket_general": "general",
            }
        )
    )


def _config_with_external() -> NexusConfig:
    return NexusConfig.from_secrets_json(
        json.dumps(
            {
                "external_s3_endpoint": "https://external.example.com",
                "external_s3_region": "us-east-1",
                "external_s3_access_key": "ext-fake-access",
                "external_s3_secret_key": "ext-fake-secret",
                "external_s3_bucket": "ext-bucket",
                "external_s3_label": "Acme S3",
            }
        )
    )


def _config_all_three() -> NexusConfig:
    fields: dict[str, Any] = {}
    for cfg in (_config_with_r2(), _config_with_hetzner(), _config_with_external()):
        for k, v in cfg.model_dump().items():
            if v is not None and v != "":
                fields[k] = v
    return NexusConfig.from_secrets_json(json.dumps(fields))


# -- has_* predicates -----------------------------------------------


def test_filestash_has_r2_requires_all_four_fields() -> None:
    cfg = _config_with_r2()
    assert _filestash_has_r2(cfg) is True
    # Missing any one field → false. Mutate by setting one to empty.
    partial = NexusConfig.from_secrets_json(
        json.dumps({**cfg.model_dump(exclude_none=True), "r2_data_secret_key": ""})
    )
    assert _filestash_has_r2(partial) is False


def test_filestash_has_hetzner_requires_general_bucket() -> None:
    cfg = _config_with_hetzner()
    assert _filestash_has_hetzner(cfg) is True


def test_filestash_has_external_requires_all_fields() -> None:
    cfg = _config_with_external()
    assert _filestash_has_external(cfg) is True


def test_filestash_no_s3_returns_no_predicates() -> None:
    cfg = _config_no_s3()
    assert _filestash_has_r2(cfg) is False
    assert _filestash_has_hetzner(cfg) is False
    assert _filestash_has_external(cfg) is False
    assert _filestash_primary_backend(cfg) is None


# -- connections + params + primary_backend -------------------------


def test_filestash_connections_order_r2_then_hetzner_then_external() -> None:
    """the caller's iteration order: R2 first, Hetzner second, External third."""
    conns = _filestash_s3_connections(_config_all_three())
    labels = [c["label"] for c in conns]
    assert labels == ["R2 Datalake", "Hetzner Storage", "Acme S3"]


def test_filestash_connections_only_r2() -> None:
    conns = _filestash_s3_connections(_config_with_r2())
    assert conns == [{"type": "s3", "label": "R2 Datalake"}]


def test_filestash_external_label_default_when_unset() -> None:
    """external_s3_label defaults to 'External Storage' (the caller fallback)."""
    cfg = NexusConfig.from_secrets_json(
        json.dumps(
            {
                "external_s3_endpoint": "https://e.example.com",
                "external_s3_access_key": "x-fake",
                "external_s3_secret_key": "y-fake",
                "external_s3_bucket": "b",
                # external_s3_label omitted
            }
        )
    )
    conns = _filestash_s3_connections(cfg)
    assert conns == [{"type": "s3", "label": "External Storage"}]


def test_filestash_primary_backend_r2_wins() -> None:
    assert _filestash_primary_backend(_config_all_three()) == "R2 Datalake"


def test_filestash_primary_backend_hetzner_when_no_r2() -> None:
    cfg = _config_with_hetzner()
    assert _filestash_primary_backend(cfg) == "Hetzner Storage"


def test_filestash_primary_backend_external_with_label() -> None:
    cfg = _config_with_external()
    assert _filestash_primary_backend(cfg) == "Acme S3"


def test_filestash_params_external_only() -> None:
    """External-only config produces full params under its custom label."""
    params = _filestash_s3_params(_config_with_external())
    assert "Acme S3" in params
    assert params["Acme S3"]["endpoint"] == "https://external.example.com"
    assert params["Acme S3"]["region"] == "us-east-1"
    assert params["Acme S3"]["path"] == "/ext-bucket/"


def test_filestash_params_hetzner_endpoint_prefixed_with_https() -> None:
    """the caller stores HETZNER_S3_SERVER bare; Filestash needs full URL."""
    params = _filestash_s3_params(_config_with_hetzner())
    assert params["Hetzner Storage"]["endpoint"] == "https://hetzner-s3-fake-host"


def test_filestash_params_r2_path_uses_bucket() -> None:
    params = _filestash_s3_params(_config_with_r2())
    assert params["R2 Datalake"]["path"] == "/datalake/"
    assert params["R2 Datalake"]["region"] == "auto"


# -- _filestash_mutate_config ---------------------------------------


def test_filestash_mutate_strips_https_from_host() -> None:
    """A pre-existing https:// prefix on .general.host gets removed."""
    pre = {"general": {"host": "https://files.example.com"}}
    post = _filestash_mutate_config(pre, config=_config_no_s3())
    assert post["general"]["host"] == "files.example.com"


def test_filestash_mutate_does_not_double_strip() -> None:
    """A bare host (no scheme) is left alone — never accidentally truncated."""
    pre = {"general": {"host": "files.example.com"}}
    post = _filestash_mutate_config(pre, config=_config_no_s3())
    assert post["general"]["host"] == "files.example.com"


def test_filestash_mutate_force_ssl_set_to_true_when_null() -> None:
    """the caller: 'force_ssl': null → 'force_ssl': true."""
    pre = {"general": {"host": "x.example.com", "force_ssl": None}}
    post = _filestash_mutate_config(pre, config=_config_no_s3())
    assert post["general"]["force_ssl"] is True


def test_filestash_mutate_force_ssl_set_to_true_when_false() -> None:
    pre = {"general": {"host": "x.example.com", "force_ssl": False}}
    post = _filestash_mutate_config(pre, config=_config_no_s3())
    assert post["general"]["force_ssl"] is True


def test_filestash_mutate_no_s3_leaves_connections_untouched() -> None:
    """If no backend is configured, .connections must NOT be overwritten."""
    pre = {"general": {"host": "x"}, "connections": [{"label": "manual"}]}
    post = _filestash_mutate_config(pre, config=_config_no_s3())
    assert post["connections"] == [{"label": "manual"}]
    assert "middleware" not in post or "attribute_mapping" not in post.get("middleware", {})


def test_filestash_mutate_with_r2_overwrites_connections_and_middleware() -> None:
    pre = {"general": {"host": "x"}, "connections": []}
    post = _filestash_mutate_config(pre, config=_config_with_r2())
    assert len(post["connections"]) == 1
    assert post["connections"][0]["label"] == "R2 Datalake"

    # Middleware params are JSON STRINGS (Filestash quirk — not nested dicts)
    assert isinstance(post["middleware"]["identity_provider"]["params"], str)
    assert isinstance(post["middleware"]["attribute_mapping"]["params"], str)
    assert post["middleware"]["attribute_mapping"]["related_backend"] == "R2 Datalake"
    decoded = json.loads(post["middleware"]["attribute_mapping"]["params"])
    assert "R2 Datalake" in decoded


def test_filestash_mutate_does_not_modify_input() -> None:
    """Pure function — input dict must remain unchanged."""
    pre = {"general": {"host": "https://x.example.com"}, "connections": []}
    pre_copy = json.loads(json.dumps(pre))
    _filestash_mutate_config(pre, config=_config_with_r2())
    assert pre == pre_copy


# -- _render_filestash_pull_script ----------------------------------


def test_render_filestash_pull_script_starts_with_set_u() -> None:
    """R1: rendered bash must begin with `set -u` (set -e omitted by design)."""
    script = _render_filestash_pull_script()
    assert script.lstrip().startswith("set -u")


def test_render_filestash_pull_script_uses_curl_dash_f() -> None:
    """R2.2c lesson: -sf, not bare -s — bare -s accepts any HTTP code."""
    script = _render_filestash_pull_script()
    assert "curl -sf" in script


def test_render_filestash_pull_script_emits_three_distinct_markers() -> None:
    script = _render_filestash_pull_script()
    assert "RESULT_PULL_NOT_READY" in script
    assert "RESULT_PULL_NO_CONFIG" in script
    assert "RESULT_PULL_OK" in script


def test_render_filestash_pull_script_base64_no_dash_w() -> None:
    """`base64 -w0` is GNU-only; we use `base64 | tr -d '\\n'` for BSD/Alpine."""
    script = _render_filestash_pull_script()
    assert "base64 -w0" not in script
    assert "tr -d" in script


def test_render_filestash_pull_script_executable_via_bash_n(tmp_path: Path) -> None:
    """`bash -n` parses the rendered script — catches shell-syntax errors."""
    script = _render_filestash_pull_script()
    f = tmp_path / "pull.sh"
    f.write_text(script)
    rc = subprocess.run(
        ["bash", "-n", str(f)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert rc.returncode == 0, rc.stderr


# -- _render_filestash_push_script ----------------------------------


def test_render_filestash_push_script_uses_heredoc_not_argv_for_b64() -> None:
    """R4: base64 (encoding S3 secrets) must NOT appear in argv on the
    remote host. Even encoded the b64 is recoverable; ``ps -ef`` on
    nexus during the brief command window would expose it. The b64
    travels via heredoc on stdin to ``base64 -d``, NOT as a positional
    arg to ``printf`` / ``echo``."""
    fake_b64 = base64.b64encode(b'{"x":"secret-do-not-leak"}').decode()
    script = _render_filestash_push_script(new_config_b64=fake_b64)
    # The b64 string IS in the rendered script body (it's the only way
    # to get the bytes onto the server) — but the DECODED secret is not.
    assert "secret-do-not-leak" not in script
    # Heredoc form: cat <<'NEXUS_FS_PUSH_EOF' | base64 -d | docker exec -i ...
    assert "<<'NEXUS_FS_PUSH_EOF'" in script
    # The b64 must NOT appear after `printf` / `echo` / argv-style invocations
    # — that would leak it to remote `ps`.
    for line in script.splitlines():
        if fake_b64 in line:
            # Only allowed: the heredoc body line (just the b64, nothing else)
            assert line.strip() == fake_b64, f"b64 leaked into argv-bearing line: {line!r}"
    assert "base64 -d" in script
    assert "docker exec -i filestash" in script


def test_render_filestash_push_script_pipefail_enabled() -> None:
    """Without `set -o pipefail`, a base64 -d failure would be masked
    by docker exec's exit status. Pin the option in the rendered script."""
    fake_b64 = base64.b64encode(b"{}").decode()
    script = _render_filestash_push_script(new_config_b64=fake_b64)
    assert "set -o pipefail" in script


def test_render_filestash_push_script_rejects_non_b64_input() -> None:
    """Defensive guard: non-base64 alphabet → ValueError immediately."""
    with pytest.raises(ValueError, match="base64 alphabet"):
        _render_filestash_push_script(new_config_b64="not!base64!")


def test_render_filestash_push_script_emits_result_lines() -> None:
    script = _render_filestash_push_script(new_config_b64=base64.b64encode(b"{}").decode())
    assert "RESULT hook=filestash status=configured" in script
    assert "RESULT hook=filestash status=failed" in script


def test_render_filestash_push_script_executable_via_bash_n(tmp_path: Path) -> None:
    fake_b64 = base64.b64encode(b'{"general":{"host":"x"}}').decode()
    script = _render_filestash_push_script(new_config_b64=fake_b64)
    f = tmp_path / "push.sh"
    f.write_text(script)
    rc = subprocess.run(
        ["bash", "-n", str(f)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert rc.returncode == 0, rc.stderr


# -- _parse_filestash_pull_output -----------------------------------


def test_parse_pull_output_not_ready() -> None:
    assert _parse_filestash_pull_output("RESULT_PULL_NOT_READY\n") == "not-ready"


def test_parse_pull_output_no_config() -> None:
    assert _parse_filestash_pull_output("RESULT_PULL_NO_CONFIG\n") == "not-ready"


def test_parse_pull_output_valid_b64_returns_dict() -> None:
    b64 = base64.b64encode(b'{"general": {"host": "files.example.com"}}').decode()
    out = _parse_filestash_pull_output(f"RESULT_PULL_OK {b64}\n")
    assert isinstance(out, dict)
    assert out["general"]["host"] == "files.example.com"


def test_parse_pull_output_invalid_b64_returns_none() -> None:
    """Marker present but base64 bad → parse-fail signal, callers treat as failed."""
    out = _parse_filestash_pull_output("RESULT_PULL_OK !!!not-base64!!!\n")
    assert out is None


def test_parse_pull_output_valid_b64_but_not_json() -> None:
    b64 = base64.b64encode(b"not json").decode()
    out = _parse_filestash_pull_output(f"RESULT_PULL_OK {b64}\n")
    assert out is None


def test_parse_pull_output_valid_json_but_not_dict() -> None:
    """A JSON list at top level isn't a config — reject."""
    b64 = base64.b64encode(b"[1, 2, 3]").decode()
    out = _parse_filestash_pull_output(f"RESULT_PULL_OK {b64}\n")
    assert out is None


def test_parse_pull_output_no_marker_returns_none() -> None:
    assert _parse_filestash_pull_output("random unrelated stdout\n") is None


# -- configure_filestash end-to-end ---------------------------------


def _runner_returning(
    stdouts: list[str],
) -> Callable[[str], subprocess.CompletedProcess[str]]:
    """Stateful runner: returns each stdout in order on successive calls."""
    state = {"i": 0}

    def runner(_script: str) -> subprocess.CompletedProcess[str]:
        out = stdouts[state["i"]]
        state["i"] += 1
        return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout=out, stderr="")

    return runner


def test_configure_filestash_happy_path_writes_configured() -> None:
    initial = {"general": {"host": "https://files.example.com", "force_ssl": None}}
    pull_b64 = base64.b64encode(json.dumps(initial).encode()).decode()
    runner = _runner_returning(
        [
            f"RESULT_PULL_OK {pull_b64}\n",
            "RESULT hook=filestash status=configured\n",
        ]
    )
    result = configure_filestash(_config_with_r2(), script_runner=runner)
    assert result == HookResult(name="filestash", status="configured")


def test_configure_filestash_skipped_not_ready_short_circuits() -> None:
    """When stage 1 reports not-ready we don't even render stage 2."""
    runner_call_count = {"n": 0}

    def runner(_script: str) -> subprocess.CompletedProcess[str]:
        runner_call_count["n"] += 1
        return subprocess.CompletedProcess(
            args=["ssh"],
            returncode=0,
            stdout="RESULT_PULL_NOT_READY\n",
            stderr="",
        )

    result = configure_filestash(_config_no_s3(), script_runner=runner)
    assert result == HookResult(name="filestash", status="skipped-not-ready")
    assert runner_call_count["n"] == 1  # No stage 2 invocation


def test_configure_filestash_no_config_marker_short_circuits() -> None:
    runner_call_count = {"n": 0}

    def runner(_script: str) -> subprocess.CompletedProcess[str]:
        runner_call_count["n"] += 1
        return subprocess.CompletedProcess(
            args=["ssh"], returncode=0, stdout="RESULT_PULL_NO_CONFIG\n", stderr=""
        )

    result = configure_filestash(_config_no_s3(), script_runner=runner)
    assert result == HookResult(name="filestash", status="skipped-not-ready")
    assert runner_call_count["n"] == 1


def test_configure_filestash_pull_unparseable_returns_failed() -> None:
    """Marker line malformed → failed, not skipped (we couldn't read state)."""
    runner = _runner_returning(["nothing useful here\n"])
    result = configure_filestash(_config_no_s3(), script_runner=runner)
    assert result == HookResult(name="filestash", status="failed")


def test_configure_filestash_forwards_remote_diagnostics_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Remote ``  ⚠ …`` / ``  ✗ …`` lines must reach local stderr so
    operators can debug failures from the deploy log, not just see
    ``status=failed``. Mirrors the bash-hook orchestrator's pattern.
    """
    initial = {"general": {"host": "x"}}
    pull_b64 = base64.b64encode(json.dumps(initial).encode()).decode()
    # Pull stage emits a warning + the OK marker; push stage emits a
    # warning + the failed RESULT.
    runner = _runner_returning(
        [
            f"  ⚠ pull-stage diagnostic warning\nRESULT_PULL_OK {pull_b64}\n",
            "  ✗ push-stage diagnostic\nRESULT hook=filestash status=failed\n",
        ]
    )
    configure_filestash(_config_no_s3(), script_runner=runner)
    captured = capsys.readouterr()
    assert "pull-stage diagnostic warning" in captured.err
    assert "push-stage diagnostic" in captured.err
    # Marker lines must NOT be forwarded (those are wire-format only)
    assert "RESULT_PULL_OK" not in captured.err
    assert "RESULT hook=filestash" not in captured.err


def test_configure_filestash_push_failed_returns_failed() -> None:
    initial = {"general": {"host": "x.example.com"}}
    pull_b64 = base64.b64encode(json.dumps(initial).encode()).decode()
    runner = _runner_returning(
        [
            f"RESULT_PULL_OK {pull_b64}\n",
            "RESULT hook=filestash status=failed\n",
        ]
    )
    result = configure_filestash(_config_no_s3(), script_runner=runner)
    assert result == HookResult(name="filestash", status="failed")


def test_configure_filestash_push_no_result_line_counts_as_failed() -> None:
    """Stage 2 returns stdout but no parseable RESULT line → failed."""
    initial = {"general": {"host": "x"}}
    pull_b64 = base64.b64encode(json.dumps(initial).encode()).decode()
    runner = _runner_returning([f"RESULT_PULL_OK {pull_b64}\n", "ssh died mid-restart\n"])
    result = configure_filestash(_config_no_s3(), script_runner=runner)
    assert result == HookResult(name="filestash", status="failed")


def test_configure_filestash_secrets_not_in_rendered_push_script() -> None:
    """End-to-end R4: S3 secret key should never reach a rendered argv.

    The mutated config contains the R2 secret key. We capture stage 2's
    rendered script and assert the secret string is NOT present in
    plaintext (it's base64-encoded inside the rendered script, which
    is on stdin to ssh, NOT argv).
    """
    initial = {"general": {"host": "x"}}
    pull_b64 = base64.b64encode(json.dumps(initial).encode()).decode()
    captured: list[str] = []

    def runner(script: str) -> subprocess.CompletedProcess[str]:
        captured.append(script)
        if len(captured) == 1:
            return subprocess.CompletedProcess(
                args=["ssh"], returncode=0, stdout=f"RESULT_PULL_OK {pull_b64}\n", stderr=""
            )
        return subprocess.CompletedProcess(
            args=["ssh"],
            returncode=0,
            stdout="RESULT hook=filestash status=configured\n",
            stderr="",
        )

    configure_filestash(_config_with_r2(), script_runner=runner)
    # Stage 2 script — assert plaintext secret absent
    assert len(captured) == 2
    assert "r2-fake-secret" not in captured[1]
    assert "r2-fake-access" not in captured[1]


def test_run_admin_setups_dispatches_filestash_via_python_path() -> None:
    """run_admin_setups routes 'filestash' through configure_filestash."""
    initial = {"general": {"host": "x"}}
    pull_b64 = base64.b64encode(json.dumps(initial).encode()).decode()
    runner = _runner_returning(
        [
            f"RESULT_PULL_OK {pull_b64}\n",
            "RESULT hook=filestash status=configured\n",
        ]
    )
    result = run_admin_setups(_make_config(), _make_env(), ["filestash"], script_runner=runner)
    assert result.hooks == (HookResult(name="filestash", status="configured"),)


def test_run_admin_setups_dispatches_bash_and_python_hooks_together() -> None:
    """Both registries dispatched in one call. Bash runs first, then Python."""
    initial = {"general": {"host": "x"}}
    pull_b64 = base64.b64encode(json.dumps(initial).encode()).decode()
    runner = _runner_returning(
        [
            "RESULT hook=portainer status=configured\n",
            f"RESULT_PULL_OK {pull_b64}\n",
            "RESULT hook=filestash status=configured\n",
        ]
    )
    result = run_admin_setups(
        _make_config(), _make_env(), ["portainer", "filestash"], script_runner=runner
    )
    names = {h.name for h in result.hooks}
    assert names == {"portainer", "filestash"}
    assert result.is_success


# ---------------------------------------------------------------------------
# SUBDOMAIN_SEPARATOR — Issue #540 (wiki site_url)
# ---------------------------------------------------------------------------


def test_render_wikijs_hook_uses_separator_in_site_url() -> None:
    """siteUrl in the rendered GraphQL mutation honors
    BootstrapEnv.subdomain_separator. With separator='-' the
    rendered URL is ``wiki-user1.example.com``, not
    ``wiki.user1.example.com``. Without this fix, Wiki.js would
    redirect users to a host that doesn't resolve under
    flat-subdomain tenants."""
    env = BootstrapEnv(
        domain="user1.example.com",
        admin_email="user1@example.com",
        forgejo_user_email="user1@example.com",
        subdomain_separator="-",
    )
    config = _make_config(wikijs_admin_password="pw")
    script = render_wikijs_hook(config, env)
    # The site URL is shlex-quoted into the rendered bash. Pinning
    # the SHELL-QUOTED form (``'…'``) rather than the bare URL makes
    # the assertion more specific AND dodges CodeQL's
    # py/incomplete-url-substring-sanitization rule, which heuristically
    # flags ``<bare-domain> in container`` patterns in tests.
    assert shlex.quote("https://wiki-user1.example.com") in script
    # And the dot form's shlex-quoted shape must NOT appear (would
    # be a regression).
    assert shlex.quote("https://wiki.user1.example.com") not in script


def test_render_wikijs_hook_default_separator_is_dot_form_unchanged() -> None:
    """Default-tenant render is byte-identical to pre-#540."""
    env = BootstrapEnv(
        domain="example.com",
        admin_email="admin@example.com",
        forgejo_user_email="user@example.com",
    )
    config = _make_config(wikijs_admin_password="pw")
    script = render_wikijs_hook(config, env)
    assert shlex.quote("https://wiki.example.com") in script


def test_render_redpanda_hook_builds_json_with_jq_not_printf() -> None:
    """A password with a quote must not produce a malformed request body.

    `random_password.redpanda_admin` sets `special = false`, so today the
    value is alphanumeric and printf would be safe. That is a coupling
    between a .tf file and this one with nothing enforcing it, and the
    failure mode -- a 400 from a body the reader cannot see -- is
    unpleasant to debug.

    The password goes to jq on stdin rather than through `--arg`, which
    would put it back into jq's argv inside the container and undo the
    reason the whole hook pipes it.
    """
    script = render_redpanda_hook(_make_config(), _make_env())
    # Comment lines stripped first: the hook explains why --arg is wrong,
    # and a plain substring check matches its own explanation. Third time
    # that trap has been hit in this repo, hence the note.
    commands = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))

    assert "jq -Rsc" in commands
    assert "jq --arg" not in commands, "--arg puts the password in jq's argv"
    assert 'printf \'{"username"' not in commands, "the body must not be built by printf"


def test_render_redpanda_hook_masks_the_password_in_error_output() -> None:
    """Diagnostics must not be able to print the password.

    The bodies this API returns carry only a message and a code, so this
    is precaution rather than an observed leak — but the logs are public
    and CLAUDE.md's rule is absolute. Bash parameter expansion is used so
    the value never reaches sed's argv either.
    """
    script = render_redpanda_hook(_make_config(), _make_env())

    for var in ("CREATE_BODY", "UPDATE_BODY"):
        assert f'{var}=${{{var}//"$REDPANDA_PASSWORD"/***}}' in script, (
            f"{var} is printed to stderr and must be masked first"
        )


def test_render_redpanda_hook_emits_real_line_continuations() -> None:
    """A single backslash in the f-string is eaten by Python, not bash.

    Such a continuation renders as one long line with the indentation
    folded in. Harmless for a command, but the same mistake on a `#`
    comment line silently swallows whatever follows it -- a command that
    then never runs, in a hook nobody reads again after it works once.

    The fragment must end its line. Checking only that the line ends in
    a backslash is not enough: a collapsed line still ends with the
    backslash of the *next* continuation, so that weaker form passed
    while the defect was present. Found by mutation, not by reading.
    """
    script = render_redpanda_hook(_make_config(), _make_env())

    for fragment in ("| docker exec -i redpanda", "-w '%{http_code}'"):
        hits = [line.rstrip() for line in script.splitlines() if fragment in line]
        assert hits, f"fragment vanished from the hook: {fragment!r}"
        for line in hits:
            assert line.endswith(fragment + " \\"), (
                "continuation collapsed -- Python ate the backslash, so the "
                f"command folded onto one line: {line!r}"
            )


def test_render_redpanda_hook_uses_data_binary() -> None:
    """`--data-binary @-`, the form used 21 times elsewhere in this module.

    `-d @-` strips newlines from the payload. jq -Rsc emits compact JSON
    so it makes no difference to this body today, but a body that ever
    gains a newline would be silently altered, and the module already
    settled on the safe form.
    """
    script = render_redpanda_hook(_make_config(), _make_env())
    commands = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert commands.count("--data-binary @-") == 2, "both the POST and the PUT"
    assert "-d @-" not in commands


def test_render_redpanda_hook_does_not_double_the_transport_code() -> None:
    """`|| echo "000"` after a `-w '%{http_code}'` curl yields `000000`.

    curl writes 000 to stdout when it cannot connect *and* exits
    non-zero, so the echo appends a second 000. The hook prints the code
    in its diagnostic, so the message would read "HTTP 000000" while the
    comment beside it explains what 000 means.

    CLAUDE.md names this trap, and notes that the `|| echo "000"` form
    used elsewhere in this module is harmless only because those call
    sites compare the value against a success code instead of printing
    it. Copied without that audit, it becomes this.
    """
    script = render_redpanda_hook(_make_config(), _make_env())
    commands = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))

    assert '|| echo "000"' not in commands
    for var in ("CREATE_CODE", "UPDATE_CODE"):
        assert f"{var}=${{{var}:-000}}" in commands, (
            f"{var} must default to 000 rather than appending a second one"
        )


def test_render_redpanda_hook_never_attributes_a_stale_body_to_a_new_request() -> None:
    """A transport failure must not inherit the previous response.

    `curl -o FILE` does not truncate FILE when it never reaches the
    server. Measured inside redpandadata/redpanda:v24.3.1 (curl 7.88.1):
    a PUT to a closed port exits non-zero, writes 000, and leaves the
    earlier body untouched. So a broker that died between the POST and
    the PUT would have reported

        HTTP 000: {"message":"User already exists"}

    naming a conflict that never happened, while the real fault was that
    nothing answered. Four defences, all asserted here:

    1. The response path is unique per invocation. Before #801 gave
       `spin-up.yml` a `concurrency:` group, two runs really could reach
       this hook at once, and a shared path would cross their responses.
    2. Every request clears the file first — consume-after-read alone is
       not enough, because a deploy interrupted between the write and the
       read never reaches the delete.
    3. Every read consumes the file in the same exec, so no body outlives
       the request that produced it.
    4. The "already exists" branch is gated on a real HTTP status. At 000
       there is no response to interpret.
    """
    script = render_redpanda_hook(_make_config(), _make_env())
    lines = _fold_continuations(script)

    path_assignments = [line for line in lines if line.strip().startswith("RP_OUT=")]
    assert len(path_assignments) == 1, (
        f"expected one response-path assignment, found {len(path_assignments)}"
    )
    assert "$$" in path_assignments[0], (
        "the response path must be unique per invocation — two concurrent "
        f"runs would otherwise share it: {path_assignments[0].strip()}"
    )

    reads = [line for line in lines if "cat " in line and "$RP_OUT" in line]
    assert len(reads) == 1, f"expected one read helper, found {len(reads)}"
    assert "rm -f $RP_OUT" in reads[0] or 'rm -f "$RP_OUT"' in reads[0], (
        f"the response file must be consumed, not just read: {reads[0].strip()}"
    )
    calls = [line for line in lines if "rp_read_response" in line and "=$(" in line]
    assert len(calls) == 2, f"expected the create and update reads, found {len(calls)}"

    requests = [i for i, line in enumerate(lines) if "-X POST" in line or "-X PUT" in line]
    assert len(requests) == 2, f"expected two Admin API requests, found {len(requests)}"
    for index in requests:
        preceding = lines[max(0, index - 4) : index]
        assert any("rp_clear_response" in line for line in preceding), (
            "each request must clear the response file first; nothing clears "
            f"before: {lines[index].strip()}"
        )

    guard = [line for line in lines if "already exists" in line and "grep" in line]
    assert len(guard) == 1, f"expected one 'already exists' branch, found {len(guard)}"
    assert '"$CREATE_CODE" != "000"' in guard[0], (
        f"the rotation branch must require a real HTTP response, not 000: {guard[0].strip()}"
    )


def test_render_redpanda_hook_asks_the_broker_whether_the_user_exists() -> None:
    """The restart gate must not be inferred from the create's status.

    Measured against a live v24.3.1 broker: `POST /v1/security/users`
    answers 200 both for a new user and for a re-create with an
    unchanged password, and only returns 500 "User already exists" when
    the password differs. So a re-deploy with the same Infisical
    password is indistinguishable from a first install if you read the
    create's code — `USER_EXISTED` stayed false and the broker was
    restarted on every spin-up.

    Observed in production on 2026-09-06: compose reported
    `Container redpanda Running`, having left the container alone, while
    its StartedAt moved into the services-configure window.

    The flag must therefore come from a GET, and it must be established
    before the create runs.
    """
    script = render_redpanda_hook(_make_config(), _make_env())
    lines = _fold_continuations(script)

    urls = [line.strip() for line in lines if line.strip().startswith("RP_URL=")]
    assert urls == ["RP_URL=http://localhost:9644/v1/security/users"], (
        f"the probe is only meaningful against the users endpoint, got {urls}"
    )

    probes = [
        i
        for i, line in enumerate(lines)
        if "$RP_URL" in line and '"nexus-redpanda"' in line and "grep" in line
    ]
    assert len(probes) == 1, (
        f"expected one existence probe against the users endpoint, found {len(probes)}"
    )
    # The whole curl invocation, not a list of options to forbid. Rejecting
    # `-X ` alone let `--request POST`, `-d`, `--data`, `--form` and every
    # other body-or-method option straight through — a probe silently turned
    # into a write would satisfy every other assertion here while creating
    # the very user it claims to be looking for.
    probe = lines[probes[0]]
    invocation = re.search(r"curl\b.*?(?=\s+2>/dev/null)", probe)
    assert invocation is not None, f"no curl invocation found in the probe: {probe.strip()}"
    assert invocation.group(0) == 'curl -s --connect-timeout 3 --max-time 15 "$RP_URL"', (
        f"the probe must be exactly this read-only GET, got: {invocation.group(0)}"
    )

    creates = [i for i, line in enumerate(lines) if "-X POST" in line]
    assert len(creates) == 1, f"expected one create, found {len(creates)}"
    assert probes[0] < creates[0], (
        "the probe must run before the create — inferring existence from the "
        "create's status code is the defect this guards"
    )

    assignments = [i for i, line in enumerate(lines) if line.strip() == "USER_EXISTED=true"]
    assert assignments, "nothing ever sets USER_EXISTED=true"
    # Between the probe and the create, not merely after the probe. The
    # POST-conflict branch sets this flag too, so "any assignment later
    # than the probe" is satisfied even by a hook that never wires the
    # probe to anything at all.
    assert any(probes[0] < i < creates[0] for i in assignments), (
        "the GET branch must be what sets the flag; the only assignments "
        "found belong to the create-conflict path"
    )

    restarts = [i for i, line in enumerate(lines) if "compose" in line and "restart" in line]
    assert restarts, "no restart found; has the hook changed shape?"
    assert all(i > probes[0] for i in restarts), (
        "the restart decision must come after the probe that informs it"
    )


def _fold_continuations(script: str) -> list[str]:
    """Join backslash-continued physical lines, then drop comments.

    Each Admin API call renders as four physical lines held together by
    a trailing `\\`. An assertion that needs to know *which* request
    carries a fragment has to see the whole command as one string.
    """
    folded: list[str] = []
    buffer = ""
    for line in script.splitlines():
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            buffer += stripped[:-1].rstrip() + " "
            continue
        folded.append(buffer + stripped.strip() if buffer else stripped)
        buffer = ""
    if buffer:
        folded.append(buffer)
    return [line for line in folded if not line.lstrip().startswith("#")]


def test_render_redpanda_hook_bounds_both_admin_api_writes() -> None:
    """Both writes carry a connect and a total timeout.

    `SSHClient.run_script` takes `timeout: float | None = None` and the
    services-configure phase does not pass one, so a broker that accepts
    the connection and then stops answering would hang the deploy with no
    upper bound. The readiness poll in this same hook is already bounded
    at 2s/5s; the writes were the exception.
    """
    script = render_redpanda_hook(_make_config(), _make_env())
    timeout = "--connect-timeout 3 --max-time 30"
    lines = _fold_continuations(script)
    for label, marker in (
        ("POST", '-X POST "$RP_URL"'),
        ("PUT", '-X PUT "$RP_URL/nexus-redpanda"'),
    ):
        matching = [line for line in lines if marker in line]
        assert len(matching) == 1, (
            f"expected exactly one {label} to the Admin API, found {len(matching)}"
        )
        # Per request, not across the script: counting the fragment in
        # the whole hook stayed green when both timeouts sat on the POST
        # and the PUT had none.
        assert matching[0].count(timeout) == 1, (
            f"the {label} must carry exactly one {timeout!r}, got: {matching[0]}"
        )


# ---------------------------------------------------------------------------
# Unity Catalog (create the `unity` catalog on a fresh metastore)
# ---------------------------------------------------------------------------


def test_render_unity_catalog_hook_basic() -> None:
    script = render_unity_catalog_hook(_make_config(), _make_env())
    assert "unity_catalog_hook()" in script
    # `docker exec` with the container's own wget, not host curl: this API
    # publishes no port, and the image has no curl.
    assert "docker exec unity-catalog wget" in script
    assert "curl" not in script
    assert "--post-data" in script
    assert "RESULT hook=unity-catalog" in script


def test_render_unity_catalog_hook_asks_before_creating() -> None:
    """Idempotent by a GET, not by tolerating a failed POST.

    A spin-up runs this on every deploy, so the second run must report
    `already-configured` rather than failing on a catalog that exists.
    """
    script = render_unity_catalog_hook(_make_config(), _make_env())
    assert "/api/2.1/unity-catalog/catalogs/unity" in script
    assert "status=already-configured" in script


def test_render_unity_catalog_hook_rechecks_after_a_failed_post() -> None:
    """A losing race must report already-configured, not failed.

    Two deploys could reach this hook at once — spin-up.yml had no concurrency
    group before #801 — and a duplicate POST is refused. Reporting `failed` for a
    catalog that demonstrably exists is a false alarm in a workflow log people
    are meant to trust, so the hook asks again before saying so.
    """
    script = render_unity_catalog_hook(_make_config(), _make_env())
    # Once to skip creation, once after a failed POST.
    assert script.count("/api/2.1/unity-catalog/catalogs/unity") == 2
    assert script.count("status=already-configured") == 2
    assert "status=failed" in script


def test_render_unity_catalog_hook_bounds_every_probe() -> None:
    """Every wget carries -T, the readiness loop's included.

    BusyBox wget defaults to a 900-second network read timeout. A server that
    accepts the connection and then stalls would hang the hook for a quarter of
    an hour per call, and the loop's `$SECONDS < 180` bound does not help --
    that check only runs between iterations, never during one. Same reason
    `_render_wait_healthy` passes curl a `--max-time`.

    Asserted over ALL calls rather than the one a reviewer happened to flag:
    the flagged line was the third of four.
    """
    script = render_unity_catalog_hook(_make_config(), _make_env())
    calls = [line for line in script.splitlines() if "wget" in line]
    assert calls, "no wget call rendered — this test would pass vacuously"
    assert all(" -T " in line for line in calls), calls


def test_render_lakekeeper_hook_basic() -> None:
    script = render_lakekeeper_hook(_make_config(), _make_env())
    assert "lakekeeper_hook()" in script
    # Host curl against the published port, not `docker exec`: the Lakekeeper
    # image is distroless -- no shell, no curl, no wget to exec into.
    assert "http://localhost:8195" in script
    assert "docker exec" not in script
    assert "RESULT hook=lakekeeper" in script


def test_render_lakekeeper_hook_bootstraps_before_creating_the_warehouse() -> None:
    """The bootstrap POST must precede the warehouse POST.

    Creating a warehouse on a server that has not been bootstrapped returns
    `404 ProjectNotFound` for the default project id -- measured against a
    fresh database. Ordering is the whole contract here, so assert on
    positions rather than mere presence.
    """
    script = render_lakekeeper_hook(_make_config(), _make_env())
    boot = script.index("-X POST http://localhost:8195/management/v1/bootstrap")
    warehouse = script.index("-X POST http://localhost:8195/management/v1/warehouse")
    assert boot < warehouse, "warehouse creation is rendered before the bootstrap"


def test_render_lakekeeper_hook_skips_the_bootstrap_when_already_done() -> None:
    """A re-deploy must not re-POST the bootstrap.

    `/management/v1/info` reports `bootstrapped`, and the hook branches on it
    rather than POSTing and tolerating the error.
    """
    script = render_lakekeeper_hook(_make_config(), _make_env())
    assert "/management/v1/info" in script
    assert ".bootstrapped // false" in script
    assert '[ "$BOOTSTRAPPED" != "true" ]' in script


def test_render_lakekeeper_hook_does_not_fail_on_a_refused_bootstrap() -> None:
    """A non-2xx bootstrap warns and continues; it does not end the hook.

    Re-POSTing the bootstrap on a server that already has one returns
    `400 CatalogAlreadyBootstrapped` (measured). Since BOOTSTRAPPED defaults
    to "false" whenever `/management/v1/info` does not answer, one unanswered
    call would otherwise walk the hook into that 400 and make it report
    `failed` for a stack whose warehouse exists. The warehouse check is
    ground truth, so the bootstrap branch must fall through to it.
    """
    script = render_lakekeeper_hook(_make_config(), _make_env())
    boot_case = script.split("BOOT_CODE=${BOOT_CODE:-000}")[1].split("esac")[0]
    assert "status=failed" not in boot_case, boot_case
    assert "return 0" not in boot_case, boot_case
    assert "$BOOT_CODE" in boot_case  # the code still reaches the log


def test_render_lakekeeper_hook_asks_before_creating() -> None:
    """Idempotent by a GET on the warehouse list, not by tolerating a failure.

    A duplicate create returns `400 CreateWarehouseStorageProfileOverlap`,
    which is indistinguishable from a genuinely bad profile, so the status
    code alone cannot carry idempotency.
    """
    script = render_lakekeeper_hook(_make_config(), _make_env())
    assert script.count("status=already-configured") == 2
    assert "status=failed" in script


def test_render_lakekeeper_hook_keeps_the_r2_secret_out_of_argv() -> None:
    """The secret reaches jq through the environment, never as an argument.

    Anything in argv is readable via `ps` by any user on the box. The rendered
    script may mention the env var NAMES, but the secret's value must appear
    only in the `NEXUS_SK=` assignment that prefixes the jq call -- never
    inside a `--arg` or on the curl command line.
    """
    script = render_lakekeeper_hook(_make_config(), _make_env())
    assert "env.NEXUS_SK" in script
    assert "env.NEXUS_AK" in script
    # The value appears only inside env assignments. This is the load-bearing
    # assertion and it does not care about line layout -- a `--arg sk 'r2-sk'`
    # moved onto a line of its own still fails it, because that line carries
    # no `NEXUS_SK=`. Verified by mutation, both when the rogue --arg shares a
    # line with another and when it sits alone.
    #
    # Deliberately NOT an exact count. It was `== 1` until the hook grew a
    # second jq call -- the in-place repair of an existing warehouse -- and
    # the test failed on a change that was perfectly safe. A count pins the
    # shape of the script; what matters is that no occurrence escapes argv.
    assert "r2-sk" in script, "secret never rendered — this test would pass vacuously"

    # Strip the sanctioned occurrences, then require the secret to be gone.
    # Stronger than checking each line that mentions it: this leaves nothing
    # for a second, differently-shaped exposure to hide behind, and it does
    # not care where line breaks fall.
    remainder = re.sub(r"NEXUS_SK=(?:'[^']*'|\S+)", "NEXUS_SK=<redacted>", script)
    assert "r2-sk" not in remainder, (
        "the R2 secret appears outside a NEXUS_SK= env assignment:\n"
        + "\n".join(line for line in remainder.splitlines() if "r2-sk" in line)
    )
    assert "--arg" in script  # non-secret args legitimately use --arg


def test_render_lakekeeper_hook_storage_profile_matches_r2() -> None:
    """The profile carries the four settings R2 actually requires.

    Each one was measured against a live catalogue, and dropping any of them
    breaks a different thing: `s3-compat` + path-style because R2 is not AWS,
    `sts-enabled: false` because R2 has no STS endpoint, and remote signing
    because with both off Lakekeeper vends no credentials at all and the first
    write dies with `AWS Error ACCESS_DENIED`.
    """
    script = render_lakekeeper_hook(_make_config(), _make_env())
    profile = json.loads(script.split("--argjson profile '")[1].split("'")[0])
    assert profile["flavor"] == "s3-compat"
    assert profile["path-style-access"] is True
    assert profile["sts-enabled"] is False
    assert profile["remote-signing-enabled"] is True
    # `path`, not the `auto` default. With `auto` Lakekeeper reads
    # `<account>.r2.cloudflarestorage.com/<bucket>/<key>` as virtual-hosted
    # and takes the ACCOUNT ID for the bucket, so the signing request is
    # authorised against a warehouse that does not exist and every write
    # fails with `SignError: Failed to sign request 400`. Measured on a live
    # deployment, where the audit log showed the table-location as
    # `s3://<account id>/<bucket>/...`.
    assert profile["remote-signing-url-style"] == "path"
    # The shared data bucket is addressed at its root by Unity Catalog and
    # pg-ducklake, so the warehouse has to own a subtree rather than the top.
    assert profile["key-prefix"] == "lakekeeper"


def test_render_lakekeeper_hook_repairs_a_stale_url_style() -> None:
    """An existing warehouse with the wrong url-style is repaired, not accepted.

    A warehouse created before `remote-signing-url-style` was pinned carries
    `auto`, and against R2 that makes every write fail with
    `SignError: Failed to sign request 400`. Reporting `already-configured`
    over it would be a green line above a catalogue nothing can write to.

    Recreating is not the alternative: it would discard the namespaces and
    table pointers while the Parquet files stay in R2 -- the orphaning this
    stack's docs warn about. So the hook POSTs the corrected storage profile
    to the existing warehouse instead.
    """
    script = render_lakekeeper_hook(_make_config(), _make_env())
    assert '"remote-signing-url-style"' in script
    assert "/storage" in script
    # already-configured is reached only when the style is already `path`.
    before = script.split("status=already-configured")[0]
    assert '[ "$URL_STYLE" = "path" ]' in before, (
        "already-configured is reported without checking the url-style first"
    )


def test_render_lakekeeper_hook_skips_without_object_storage() -> None:
    """No R2, no warehouse -- and a skip rather than a failure.

    The catalogue still runs and its UI still works; there is simply nothing
    to point a warehouse at.
    """
    for missing in (
        "r2_data_bucket",
        "r2_data_endpoint",
        "r2_data_access_key",
        "r2_data_secret_key",
    ):
        script = render_lakekeeper_hook(_make_config(**{missing: ""}), _make_env())
        assert script.strip() == 'echo "RESULT hook=lakekeeper status=skipped-not-ready"', missing


def test_lakekeeper_hook_is_registered() -> None:
    """Registered under the services.yaml key.

    Without it a fresh Lakekeeper answers /health while holding no warehouse,
    and every PyIceberg call fails with `NoSuchWarehouseException` against a
    stack that looks entirely healthy.
    """
    from nexus_deploy.services import _HOOK_REGISTRY

    assert _HOOK_REGISTRY["lakekeeper"] is render_lakekeeper_hook


def test_unity_catalog_hook_is_registered() -> None:
    """Registered under the services.yaml key.

    Without the hook a fresh PostgreSQL metastore has no `unity` catalog, and
    every Spark query fails with `404 CATALOG_NOT_FOUND` against a stack whose
    container is healthy and whose API answers.
    """
    from nexus_deploy.services import _HOOK_REGISTRY

    assert _HOOK_REGISTRY["unity-catalog"] is render_unity_catalog_hook


# ---------------------------------------------------------------------------
# Neo4j — replace the built-in `neo4j` user with `nexus-neo4j`
# ---------------------------------------------------------------------------

# A stand-in for `docker` that answers each of the hook's four calls from
# environment variables, logs the order they arrived in, and keeps whatever
# the create step received on stdin. The hook's control flow is then
# exercised by bash itself rather than by reading the rendered text.
_FAKE_DOCKER = """#!/usr/bin/env bash
args="$*"
echo "$args" >> "$FAKE_LOG"
case "$args" in
  *wget*) exit 0 ;;
  *"SHOW CURRENT USER"*)
    echo "sign-in refused (fake)"
    if grep -q "SHOW CURRENT USER" "$FAKE_LOG.seen" 2>/dev/null; then exit "$SIGNIN_RETRY_RC"; fi
    echo "SHOW CURRENT USER" >> "$FAKE_LOG.seen"
    exit "$SIGNIN_RC" ;;
  *"DROP USER"*) echo "drop refused (fake)"; exit "$DROP_RC" ;;
  "exec -i neo4j sh")
    cat > "$FAKE_STDIN"
    echo "CREATE-ERROR-QUOTING-THE-STATEMENT" >&2
    exit "$CREATE_RC" ;;
esac
echo "unexpected docker call: $args" >&2
exit 99
"""


def _run_neo4j_hook(
    tmp_path: Path,
    *,
    signin_rc: int,
    create_rc: int = 0,
    drop_rc: int = 0,
    signin_retry_rc: int | None = None,
) -> tuple[str, list[str], str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(_FAKE_DOCKER)
    docker.chmod(0o755)
    log = tmp_path / "calls.log"
    stdin_capture = tmp_path / "create-stdin"
    script = render_neo4j_hook(_make_config(), _make_env())
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        "FAKE_STDIN": str(stdin_capture),
        "SIGNIN_RC": str(signin_rc),
        "SIGNIN_RETRY_RC": str(signin_rc if signin_retry_rc is None else signin_retry_rc),
        "CREATE_RC": str(create_rc),
        "DROP_RC": str(drop_rc),
        # Set on the HOST side only. The create statement must reference the
        # container's variable, so this value must never reach the pipe.
        "NEXUS_NEO4J_PASSWORD": "HOST-SIDE-VALUE-MUST-NOT-EXPAND",
    }
    done = subprocess.run(
        ["bash", "-s"], input=script, capture_output=True, text=True, env=env, check=False
    )
    calls = log.read_text().splitlines() if log.exists() else []
    stdin_seen = stdin_capture.read_text() if stdin_capture.exists() else ""
    return done.stdout + done.stderr, calls, stdin_seen


def test_neo4j_hook_is_registered() -> None:
    """Without it the stack runs with the image's built-in `neo4j` account,
    the guessable default the `nexus-` naming rule exists to prevent."""
    from nexus_deploy.services import _HOOK_REGISTRY

    assert _HOOK_REGISTRY["neo4j"] is render_neo4j_hook


def test_neo4j_hook_renders_no_secret() -> None:
    """The password is read from the container's environment, so a config
    value must not appear anywhere in the script sent over SSH."""
    canary = "NEO4JCANARY0123456789"
    script = render_neo4j_hook(_make_config(neo4j_admin_password=canary), _make_env())
    assert canary not in script


def test_neo4j_hook_fresh_database_creates_then_drops(tmp_path: Path) -> None:
    """Sign-in as nexus-neo4j refused -> create it as neo4j -> drop neo4j.

    The drop must come after the create: dropping first would leave a
    database with no account at all.
    """
    out, calls, stdin_seen = _run_neo4j_hook(tmp_path, signin_rc=1)
    assert "RESULT hook=neo4j status=configured" in out
    kinds = [
        "signin" if "SHOW CURRENT USER" in c else "drop" if "DROP USER" in c else "create"
        for c in calls
        if "wget" not in c
    ]
    assert kinds == ["signin", "create", "drop"]
    assert "CREATE USER `nexus-neo4j` IF NOT EXISTS" in stdin_seen
    assert '"$NEXUS_NEO4J_PASSWORD"' in stdin_seen
    assert "HOST-SIDE-VALUE-MUST-NOT-EXPAND" not in stdin_seen


def test_neo4j_hook_second_run_is_already_configured(tmp_path: Path) -> None:
    """nexus-neo4j signs in, so nothing is created; the drop still runs, and
    is idempotent server-side (`DROP USER neo4j IF EXISTS`)."""
    out, calls, _ = _run_neo4j_hook(tmp_path, signin_rc=0)
    assert "RESULT hook=neo4j status=already-configured" in out
    assert not any(c == "exec -i neo4j sh" for c in calls)
    assert any("DROP USER" in c for c in calls)


def test_neo4j_hook_fails_when_neither_account_works(tmp_path: Path) -> None:
    """Both refused is `failed`, not `configured` -- and the create step's own
    output is never shown, because a Cypher error can quote the statement
    and the statement holds the password."""
    out, calls, _ = _run_neo4j_hook(tmp_path, signin_rc=1, create_rc=1)
    assert "RESULT hook=neo4j status=failed" in out
    assert "CREATE-ERROR-QUOTING-THE-STATEMENT" not in out
    assert "sign-in refused (fake)" in out
    assert not any("DROP USER" in c for c in calls)


def test_neo4j_hook_asks_again_when_the_create_loses_a_race(tmp_path: Path) -> None:
    """spin-up.yml had no concurrency group before #801. A second deploy can find
    nexus-neo4j missing, then fail to create it because the first deploy has
    dropped `neo4j` in between. nexus-neo4j signing in on the second ask is
    success, not `failed`."""
    out, calls, _ = _run_neo4j_hook(tmp_path, signin_rc=1, create_rc=1, signin_retry_rc=0)
    assert "RESULT hook=neo4j status=already-configured" in out
    assert "status=failed" not in out
    assert sum("SHOW CURRENT USER" in c for c in calls) == 2
    assert any("DROP USER" in c for c in calls)


def test_neo4j_hook_fails_when_the_drop_fails(tmp_path: Path) -> None:
    """A created nexus-neo4j with `neo4j` still present is not done."""
    out, _, _ = _run_neo4j_hook(tmp_path, signin_rc=1, drop_rc=1)
    assert "RESULT hook=neo4j status=failed" in out
    assert "status=configured" not in out
    assert "drop refused (fake)" in out


# ---------------------------------------------------------------------------
# Keycloak — hand the master realm from the bootstrap admin to a permanent one
# ---------------------------------------------------------------------------

_KC_ADMIN_PW = "KcAdminPw123"
_KC_BOOT_PW = "KcBootPw456"

# A stand-in for `curl` that plays a small Keycloak with state in a JSON file.
# It mirrors what the pinned 26.7.3 was measured to do, including the two
# behaviours the hook was rebuilt around: a password with a trailing newline
# is refused, and (not used by the hook, kept as a reminder) a user PUT does
# not clear `is_temporary_admin`. Every call's argv is logged so the tests can
# check that no password or token ever appears there.
_FAKE_KEYCLOAK_CURL = r"""
import json, os, sys, urllib.parse

args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(" ".join(args) + "\n")

method, url, cfg, out, fmt, data = "GET", "", None, None, None, None
i = 0
while i < len(args):
    a = args[i]
    if a == "-X": method = args[i + 1]; i += 1
    elif a == "--config": cfg = args[i + 1]; i += 1
    elif a == "-o": out = args[i + 1]; i += 1
    elif a == "-w": fmt = args[i + 1]; i += 1
    elif a == "--data-binary": data = sys.stdin.read(); i += 1
    elif a in ("-H", "--max-time", "--connect-timeout"): i += 1
    elif a.startswith("http"): url = a
    i += 1

state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path))
users = state["users"]
flags = state.get("flags", {})
parsed = urllib.parse.urlsplit(url)
path, query = parsed.path, urllib.parse.parse_qs(parsed.query)

def respond(code, body=""):
    if out is None:
        sys.stdout.write(body)
    if fmt:
        # curl expands \\n in -w itself; the shell passes it through literally.
        sys.stdout.write(fmt.replace("\\n", "\n").replace("%{http_code}", str(code)))
    json.dump(state, open(state_path, "w"))
    sys.exit(0)

def rep(name):
    u = users[name]
    r = {"id": u["id"], "username": name, "enabled": True}
    if u["temporary"]:
        r["attributes"] = {"is_temporary_admin": ["true"]}
    return r

def caller():
    if not cfg:
        return None
    for line in open(cfg):
        if "Authorization: Bearer tok-" in line:
            name = line.split("Bearer tok-", 1)[1].rsplit('"', 1)[0]
            return name if name in users else None
    return None

def by_id(uid):
    return next((n for n, u in users.items() if u["id"] == uid), None)

if path == "/realms/master" and method == "GET":
    respond(200, "{}")

if path.endswith("/protocol/openid-connect/token"):
    form = urllib.parse.parse_qs(data, keep_blank_values=True)
    name = form.get("username", [""])[0]
    pw = form.get("password", [""])[0]
    if name == os.environ.get("FAKE_FAIL_FIRST_SIGNIN_OF", "") and not flags.get("failed_once"):
        flags["failed_once"] = True
        state["flags"] = flags
        respond(401, '{"error":"invalid_grant"}')
    if name in users and users[name]["password"] == pw:
        respond(200, json.dumps({"access_token": "tok-" + name}))
    respond(401, '{"error":"invalid_grant"}')

who = caller()
if who is None:
    respond(401, "")
if "admin" not in users[who]["roles"]:
    respond(403, "")

if path == "/admin/realms/master/users" and method == "GET":
    if "username" in query and os.environ.get("FAKE_USER_LOOKUP_FAILS"):
        respond(500, "")
    if "username" in query:
        name = query["username"][0]
        respond(200, json.dumps([rep(name)] if name in users else []))
    respond(200, json.dumps([rep(n) for n in users][: int(query.get("max", ["100"])[0])]))

if path == "/admin/realms/master/users" and method == "POST":
    body = json.loads(data)
    name = body["username"]
    if name in users:
        respond(409, "")
    state["next_id"] = state.get("next_id", 100) + 1
    users[name] = {"id": "id-%d" % state["next_id"], "password": body["credentials"][0]["value"],
                   "temporary": False, "roles": ["default-roles-master"]}
    respond(201, "")

if path == "/admin/realms/master/roles/admin":
    respond(200, json.dumps({"id": "role-admin", "name": "admin", "composite": True}))

parts = path.split("/")
if len(parts) >= 6 and parts[4] == "users":
    name = by_id(parts[5])
    if name is None:
        respond(404, "")
    tail = "/".join(parts[6:])
    if tail == "reset-password" and method == "PUT":
        users[name]["password"] = json.loads(data)["value"]
        respond(204, "")
    if tail == "role-mappings/realm" and method == "POST":
        if not os.environ.get("FAKE_ROLE_GRANT_NOOP") and any(r.get("name") == "admin" for r in json.loads(data)):
            if "admin" not in users[name]["roles"]:
                users[name]["roles"].append("admin")
        respond(204, "")
    if tail == "" and method == "DELETE":
        del users[name]
        respond(204, "")
    if tail == "" and method == "PUT":
        respond(204, "")   # measured: accepted, and is_temporary_admin kept

sys.stderr.write("unexpected fake keycloak call: %s %s\n" % (method, url))
respond(500, "")
"""


def _kc_user(password: str, *, temporary: bool, admin: bool = True, uid: str) -> dict[str, Any]:
    roles = ["default-roles-master"] + (["admin"] if admin else [])
    return {"id": uid, "password": password, "temporary": temporary, "roles": roles}


def _kc_fresh() -> dict[str, Any]:
    return {"nexus-bootstrap": _kc_user(_KC_BOOT_PW, temporary=True, uid="id-boot")}


def _kc_done() -> dict[str, Any]:
    return {"nexus": _kc_user(_KC_ADMIN_PW, temporary=False, uid="id-perm")}


def _run_keycloak_hook(
    tmp_path: Path,
    users: dict[str, Any],
    *,
    admin_pw: str = _KC_ADMIN_PW,
    boot_pw: str = _KC_BOOT_PW,
    extra_env: dict[str, str] | None = None,
) -> tuple[str, list[str], dict[str, Any]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    curl = bin_dir / "curl"
    curl.write_text(f"#!{sys.executable}\n{_FAKE_KEYCLOAK_CURL}")
    curl.chmod(0o755)
    # jq is real, but wrapped so its argv is logged too: a password passed as
    # `jq --arg` would never show up in curl's argv.
    real_jq = subprocess.run(["which", "jq"], capture_output=True, text=True).stdout.strip()
    jq = bin_dir / "jq"
    jq.write_text(
        f'#!/usr/bin/env bash\nprintf "jq %s\\n" "$*" >> "$FAKE_LOG"\nexec {real_jq} "$@"\n'
    )
    jq.chmod(0o755)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"users": users}))
    log = tmp_path / "calls.log"
    script = render_keycloak_hook(
        _make_config(
            admin_username="nexus",
            keycloak_admin_password=admin_pw,
            keycloak_bootstrap_password=boot_pw,
        ),
        _make_env(),
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        "FAKE_STATE": str(state),
        **(extra_env or {}),
    }
    done = subprocess.run(
        ["bash", "-s"],
        input="set -u\n" + script,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return done.stdout + done.stderr, calls, json.loads(state.read_text())["users"]


def _kc_summary(users: dict[str, Any]) -> dict[str, tuple[bool, bool]]:
    """username -> (temporary, has admin)"""
    return {n: (u["temporary"], "admin" in u["roles"]) for n, u in users.items()}


_needs_jq = pytest.mark.skipif(
    subprocess.run(["which", "jq"], capture_output=True).returncode != 0,
    reason="the keycloak hook builds its request bodies with jq",
)


def test_keycloak_hook_is_registered() -> None:
    """Without it every deployment keeps Keycloak's temporary bootstrap admin,
    and the admin console says so on every page."""
    from nexus_deploy.services import _HOOK_REGISTRY

    assert _HOOK_REGISTRY["keycloak"] is render_keycloak_hook


@pytest.mark.parametrize("missing", ["keycloak_admin_password", "keycloak_bootstrap_password"])
def test_keycloak_hook_skips_without_either_password(missing: str) -> None:
    script = render_keycloak_hook(_make_config(**{missing: ""}), _make_env())
    assert script.strip() == 'echo "RESULT hook=keycloak status=skipped-not-ready"'


def test_keycloak_hook_admin_username_falls_back_to_the_project_default() -> None:
    """An empty admin_username must fall back to DEFAULT_ADMIN_USERNAME, the
    same constant every other hook uses -- never to `admin` or to Keycloak's
    `temp-admin` (#780)."""
    from nexus_deploy.config import DEFAULT_ADMIN_USERNAME

    script = render_keycloak_hook(_make_config(admin_username=None), _make_env())
    assert f"local ADMIN_U={shlex.quote(DEFAULT_ADMIN_USERNAME)} " in script


@_needs_jq
def test_keycloak_hook_fresh_realm_installs_admin_and_deletes_bootstrap(tmp_path: Path) -> None:
    """A fresh realm has only `nexus-bootstrap`; afterwards only the permanent,
    non-temporary admin is left. Also the case the form-body newline broke:
    with `jq -r` the password arrived with a trailing newline and was refused."""
    out, _, users = _run_keycloak_hook(tmp_path, _kc_fresh())
    assert "RESULT hook=keycloak status=configured" in out
    assert _kc_summary(users) == {"nexus": (False, True)}
    assert users["nexus"]["password"] == _KC_ADMIN_PW


@_needs_jq
def test_keycloak_hook_second_run_changes_nothing(tmp_path: Path) -> None:
    out, calls, users = _run_keycloak_hook(tmp_path, _kc_done())
    assert "RESULT hook=keycloak status=already-configured" in out
    assert _kc_summary(users) == {"nexus": (False, True)}
    assert not any(re.search(r"-X (PUT|DELETE)|/users --data-binary", c) for c in calls)


@_needs_jq
def test_keycloak_hook_replaces_a_temporary_admin_from_an_older_deploy(tmp_path: Path) -> None:
    """Before this hook the permanent username was bootstrapped directly and
    stays flagged temporary. Keycloak will not clear that flag, so the account
    is replaced -- a new id is the proof it was recreated, not edited."""
    legacy = {"nexus": _kc_user(_KC_ADMIN_PW, temporary=True, uid="id-legacy")}
    out, _, users = _run_keycloak_hook(tmp_path, legacy)
    assert "RESULT hook=keycloak status=configured" in out
    assert _kc_summary(users) == {"nexus": (False, True)}
    assert users["nexus"]["id"] != "id-legacy"
    assert users["nexus"]["password"] == _KC_ADMIN_PW


@_needs_jq
def test_keycloak_hook_finishes_an_interrupted_replacement(tmp_path: Path) -> None:
    """Interrupted after installing `nexus-bootstrap`, before deleting the
    temporary admin: both exist, and the next run completes the hand-over."""
    half = {
        "nexus": _kc_user(_KC_ADMIN_PW, temporary=True, uid="id-legacy"),
        "nexus-bootstrap": _kc_user(_KC_BOOT_PW, temporary=False, uid="id-boot"),
    }
    out, _, users = _run_keycloak_hook(tmp_path, half)
    assert "RESULT hook=keycloak status=configured" in out
    assert _kc_summary(users) == {"nexus": (False, True)}


@_needs_jq
def test_keycloak_hook_repairs_an_admin_left_half_created(tmp_path: Path) -> None:
    """The permanent account exists with a stale password and no admin role,
    and the bootstrap account is still there: reset, grant, then delete."""
    partial = {
        **_kc_fresh(),
        "nexus": _kc_user("StalePw000", temporary=False, admin=False, uid="id-stale"),
    }
    out, _, users = _run_keycloak_hook(tmp_path, partial)
    assert "RESULT hook=keycloak status=configured" in out
    assert _kc_summary(users) == {"nexus": (False, True)}
    assert users["nexus"]["password"] == _KC_ADMIN_PW


@_needs_jq
def test_keycloak_hook_recovers_an_admin_that_signs_in_but_has_no_role(tmp_path: Path) -> None:
    """An earlier run created the admin with the right password, then its role
    grant failed, so it kept `nexus-bootstrap`. The admin now signs in -- the
    password grant does not require the role -- and gets 403 on every admin
    request. Without probing that, each run failed on the 403 and never used
    the bootstrap account that could finish the grant (#871 review)."""
    stuck = {
        **_kc_fresh(),
        "nexus": _kc_user(_KC_ADMIN_PW, temporary=False, admin=False, uid="id-norole"),
    }
    out, _, users = _run_keycloak_hook(tmp_path, stuck)
    assert "RESULT hook=keycloak status=configured" in out
    assert _kc_summary(users) == {"nexus": (False, True)}


@_needs_jq
def test_keycloak_hook_fails_without_touching_anything_when_no_account_signs_in(
    tmp_path: Path,
) -> None:
    out, calls, users = _run_keycloak_hook(
        tmp_path, _kc_done(), admin_pw="WrongAdmin9", boot_pw="WrongBoot9"
    )
    assert "RESULT hook=keycloak status=failed" in out
    assert "status=configured" not in out
    assert _kc_summary(users) == {"nexus": (False, True)}
    assert not any("/admin/" in c for c in calls)


@_needs_jq
def test_keycloak_hook_asks_again_when_a_concurrent_deploy_finished_first(
    tmp_path: Path,
) -> None:
    """Two spin-ups could run at once before #801. The loser's first admin sign-in
    comes before the winner created the account, its bootstrap sign-in after
    the winner deleted that one; the retry finds the job done."""
    out, _, users = _run_keycloak_hook(
        tmp_path, _kc_done(), extra_env={"FAKE_FAIL_FIRST_SIGNIN_OF": "nexus"}
    )
    assert "RESULT hook=keycloak status=already-configured" in out
    assert _kc_summary(users) == {"nexus": (False, True)}


@_needs_jq
def test_keycloak_hook_keeps_bootstrap_when_the_new_admin_has_no_rights(tmp_path: Path) -> None:
    """The role grant answered 204 but did nothing. The new account signs in,
    its admin request is refused -- so the only working admin must survive."""
    out, _, users = _run_keycloak_hook(
        tmp_path, _kc_fresh(), extra_env={"FAKE_ROLE_GRANT_NOOP": "1"}
    )
    assert "RESULT hook=keycloak status=failed" in out
    assert "nexus-bootstrap kept" in out
    assert "nexus-bootstrap" in users


@_needs_jq
@pytest.mark.parametrize("start", ["done", "legacy"])
def test_keycloak_hook_fails_when_it_cannot_read_the_accounts(tmp_path: Path, start: str) -> None:
    """The admin signs in, then every user lookup answers 500.

    Before the lookup reported its own failure, an unreadable answer looked
    exactly like "not temporary" and "bootstrap already gone", and the hook
    said `already-configured` about accounts it had never seen. A temporary
    admin would have stayed temporary behind a success line.
    """
    users = (
        _kc_done()
        if start == "done"
        else {"nexus": _kc_user(_KC_ADMIN_PW, temporary=True, uid="id-legacy")}
    )
    out, _, after = _run_keycloak_hook(tmp_path, users, extra_env={"FAKE_USER_LOOKUP_FAILS": "1"})
    assert "RESULT hook=keycloak status=failed" in out
    assert "already-configured" not in out
    assert "could not read nexus" in out
    assert after == users


_KC_ALL_STARTS: dict[str, Callable[[], dict[str, Any]]] = {
    "fresh": _kc_fresh,
    "done": _kc_done,
    "legacy": lambda: {"nexus": _kc_user(_KC_ADMIN_PW, temporary=True, uid="id-legacy")},
    "interrupted": lambda: {
        "nexus": _kc_user(_KC_ADMIN_PW, temporary=True, uid="id-legacy"),
        "nexus-bootstrap": _kc_user(_KC_BOOT_PW, temporary=False, uid="id-boot"),
    },
    "half-created": lambda: {
        **_kc_fresh(),
        "nexus": _kc_user("StalePw000", temporary=False, admin=False, uid="id-stale"),
    },
    "no-role": lambda: {
        **_kc_fresh(),
        "nexus": _kc_user(_KC_ADMIN_PW, temporary=False, admin=False, uid="id-norole"),
    },
}


@_needs_jq
@pytest.mark.parametrize("start", sorted(_KC_ALL_STARTS))
def test_keycloak_hook_puts_no_credential_in_any_argv(tmp_path: Path, start: str) -> None:
    """R4: neither password nor any bearer token may appear in a process
    argument list -- curl's or jq's.

    Run from every starting state, because the branches differ: the password
    reset only runs when the account already exists, so a check on one path
    would miss a password leaked there. That happened: with the check on the
    legacy path alone, a `jq --arg` in the reset branch went unnoticed.
    """
    _, calls, _ = _run_keycloak_hook(tmp_path, _KC_ALL_STARTS[start]())
    assert any(c.startswith("jq ") for c in calls), "the jq wrapper logged nothing"
    assert any(not c.startswith("jq ") for c in calls), "the fake curl logged nothing"
    joined = "\n".join(calls)
    for secret in (_KC_ADMIN_PW, _KC_BOOT_PW, "StalePw000", "tok-"):
        assert secret not in joined, f"{secret!r} reached an argv ({start})"


# ---------------------------------------------------------------------------
# Cassandra — create `nexus-cassandra`, drop the built-in `cassandra`
# ---------------------------------------------------------------------------

# Same shape as the neo4j fake: the hook's control flow is exercised by bash
# rather than read out of the rendered text. NEXUS_SIGNIN_RC decides whether
# `nexus-cassandra` can sign in, DEFAULT_SIGNIN_RC whether `cassandra` can.
_FAKE_DOCKER_CASSANDRA = """#!/usr/bin/env bash
args="$*"
echo "$args" >> "$FAKE_LOG"
case "$args" in
  *"nexus-cassandra"*"system_auth.roles"*)
    if grep -q "nexus-signin" "$FAKE_LOG.seen" 2>/dev/null; then exit "$NEXUS_SIGNIN_RETRY_RC"; fi
    echo "nexus-signin" >> "$FAKE_LOG.seen"
    exit "$NEXUS_SIGNIN_RC" ;;
  *"-u cassandra -p cassandra"*"system_auth.roles"*) exit "$DEFAULT_SIGNIN_RC" ;;
  *"DROP ROLE IF EXISTS cassandra"*) echo "drop refused (fake)"; exit "$DROP_RC" ;;
  "exec -i cassandra sh")
    cat > "$FAKE_STDIN"
    echo "CREATE-ERROR-QUOTING-THE-STATEMENT" >&2
    exit "$CREATE_RC" ;;
esac
echo "unexpected docker call: $args" >&2
exit 99
"""


def _run_cassandra_hook(
    tmp_path: Path,
    *,
    nexus_signin_rc: int,
    default_signin_rc: int = 0,
    create_rc: int = 0,
    drop_rc: int = 0,
    nexus_signin_retry_rc: int | None = None,
) -> tuple[str, list[str], str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(_FAKE_DOCKER_CASSANDRA)
    docker.chmod(0o755)
    log = tmp_path / "calls.log"
    stdin_capture = tmp_path / "create-stdin"
    script = render_cassandra_hook(_make_config(), _make_env())
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        "FAKE_STDIN": str(stdin_capture),
        "NEXUS_SIGNIN_RC": str(nexus_signin_rc),
        "NEXUS_SIGNIN_RETRY_RC": str(
            nexus_signin_rc if nexus_signin_retry_rc is None else nexus_signin_retry_rc
        ),
        "DEFAULT_SIGNIN_RC": str(default_signin_rc),
        "CREATE_RC": str(create_rc),
        "DROP_RC": str(drop_rc),
        # Host side only. The CREATE statement must reference the container's
        # variable, so this value must never reach the pipe.
        "NEXUS_CASSANDRA_PASSWORD": "HOST-SIDE-VALUE-MUST-NOT-EXPAND",
    }
    done = subprocess.run(
        ["bash", "-s"], input=script, capture_output=True, text=True, env=env, check=False
    )
    calls = log.read_text().splitlines() if log.exists() else []
    stdin_seen = stdin_capture.read_text() if stdin_capture.exists() else ""
    return done.stdout + done.stderr, calls, stdin_seen


def test_cassandra_hook_is_registered() -> None:
    """Without it the node keeps `cassandra`/`cassandra`, the guessable
    default the `nexus-` naming rule exists to prevent."""
    from nexus_deploy.services import _HOOK_REGISTRY

    assert _HOOK_REGISTRY["cassandra"] is render_cassandra_hook


def test_cassandra_hook_renders_no_secret() -> None:
    """The password comes from the container's own environment, so no config
    value may appear in the script sent over SSH."""
    canary = "CASSANDRACANARY0123456789"
    script = render_cassandra_hook(_make_config(cassandra_admin_password=canary), _make_env())
    assert canary not in script


def test_cassandra_hook_keeps_the_cql_quoting_intact() -> None:
    """The role name is hyphenated, so CQL needs it double-quoted. Without a
    raw string Python eats the escapes and the statement arrives as
    CREATE ROLE nexus-cassandra, which the parser rejects — the first
    rendered version of this hook did exactly that."""
    script = render_cassandra_hook(_make_config(), _make_env())

    assert r"\"nexus-cassandra\"" in script
    assert ";\\n" in script, "printf's newline was consumed before it reached the script"


def test_cassandra_hook_fresh_node_creates_then_drops(tmp_path: Path) -> None:
    """nexus-cassandra cannot sign in, the default can -> create, then drop.

    The drop is a separate step because you cannot drop the role you are
    logged in as.
    """
    out, calls, stdin_seen = _run_cassandra_hook(tmp_path, nexus_signin_rc=1)
    assert "RESULT hook=cassandra status=configured" in out
    kinds = [
        "nexus"
        if "nexus-cassandra" in c and "roles" in c
        else "default"
        if "-u cassandra -p cassandra" in c
        else "drop"
        if "DROP ROLE" in c
        else "create"
        for c in calls
    ]
    assert kinds == ["nexus", "default", "create", "drop"]
    assert 'CREATE ROLE IF NOT EXISTS \\"nexus-cassandra\\"' in stdin_seen
    assert '"$NEXUS_CASSANDRA_PASSWORD"' in stdin_seen
    assert "HOST-SIDE-VALUE-MUST-NOT-EXPAND" not in stdin_seen


def test_cassandra_hook_second_run_is_already_configured(tmp_path: Path) -> None:
    """nexus-cassandra signs in, so nothing is created; the drop still runs
    and is idempotent server-side."""
    out, calls, _ = _run_cassandra_hook(tmp_path, nexus_signin_rc=0)
    assert "RESULT hook=cassandra status=already-configured" in out
    assert not any(c == "exec -i cassandra sh" for c in calls)
    assert any("DROP ROLE" in c for c in calls)


def test_cassandra_hook_waits_for_an_account_not_for_the_port(tmp_path: Path) -> None:
    """CassandraRoleManager creates the default superuser on a background
    task 70s AFTER the native transport opens — measured. A hook keyed on
    the port alone runs while the only account it could use does not exist,
    so the wait is for a sign-in, and `nodetool` is never consulted."""
    out, calls, _ = _run_cassandra_hook(tmp_path, nexus_signin_rc=0)

    assert not any("nodetool" in c for c in calls), calls
    assert "status=skipped-not-ready" not in out


def test_cassandra_hook_fails_when_neither_account_works(tmp_path: Path) -> None:
    """The create step's own output is never shown: a CQL error can quote
    the statement, and the statement holds the password."""
    out, _, _ = _run_cassandra_hook(tmp_path, nexus_signin_rc=1, create_rc=1)
    assert "RESULT hook=cassandra status=failed" in out
    assert "CREATE-ERROR-QUOTING-THE-STATEMENT" not in out


def test_cassandra_hook_rechecks_after_a_losing_create(tmp_path: Path) -> None:
    """A concurrent deploy may create the role and drop the default between
    the sign-in and the create. Losing that race is `already-configured`,
    not `failed`."""
    out, _, _ = _run_cassandra_hook(
        tmp_path, nexus_signin_rc=1, create_rc=1, nexus_signin_retry_rc=0
    )
    assert "RESULT hook=cassandra status=already-configured" in out


# ---------------------------------------------------------------------------
# Hue — seed the Django superuser before the first visitor claims it
# ---------------------------------------------------------------------------

_FAKE_DOCKER_HUE = """#!/usr/bin/env bash
args="$*"
echo "$args" >> "$FAKE_LOG"
case "$args" in
  *"accounts/login"*) exit "$READY_RC" ;;
  *"exec -i"*"hue sh -c"*)
    cat > "$FAKE_STDIN"
    echo "NEXUS_HUE_RESULT $SEED_RESULT"
    exit "$SEED_RC" ;;
esac
echo "unexpected docker call: $args" >&2
exit 99
"""


def _run_hue_hook(
    tmp_path: Path,
    *,
    ready_rc: int = 0,
    seed_rc: int = 0,
    seed_result: str = "created",
    password: str = "hue-pass",
) -> tuple[str, list[str], str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(_FAKE_DOCKER_HUE)
    docker.chmod(0o755)
    log = tmp_path / "calls.log"
    stdin_capture = tmp_path / "seed-stdin"
    script = render_hue_hook(_make_config(hue_admin_password=password), _make_env())
    # The readiness loop is wall-clock bounded at 300s; a not-ready run would
    # otherwise hold the suite for five minutes.
    script = script.replace("-lt 300", "-lt 2")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        "FAKE_STDIN": str(stdin_capture),
        "READY_RC": str(ready_rc),
        "SEED_RC": str(seed_rc),
        "SEED_RESULT": seed_result,
    }
    done = subprocess.run(
        ["bash", "-s"], input=script, capture_output=True, text=True, env=env, check=False
    )
    calls = log.read_text().splitlines() if log.exists() else []
    stdin_seen = stdin_capture.read_text() if stdin_capture.exists() else ""
    return done.stdout + done.stderr, calls, stdin_seen


def test_hue_hook_is_registered() -> None:
    """Without it Hue makes the first account registered through its web UI
    a superuser — whoever opens the URL first."""
    from nexus_deploy.services import _HOOK_REGISTRY

    assert _HOOK_REGISTRY["hue"] is render_hue_hook


def test_hue_hook_keeps_the_python_quoting_intact() -> None:
    """The seed runs a Python snippet inside `hue shell -c "..."`, so its own
    quotes must stay escaped. Without a raw string Python eats them, the
    shell string ends early and the hook reports `failed` — which is exactly
    what the first rendered version did."""
    script = render_hue_hook(_make_config(hue_admin_password="x"), _make_env())

    assert r"os.environ[\"HUE_ADMIN_USERNAME\"]" in script
    assert r"os.environ[\"HUE_ADMIN_PASSWORD\"]" in script


def test_hue_hook_seeds_the_account_over_stdin(tmp_path: Path) -> None:
    """The password goes in over stdin and is read from the environment
    inside Python, so it reaches no argument list on either side."""
    out, calls, stdin_seen = _run_hue_hook(tmp_path, password="HUECANARY0123456789")

    assert "RESULT hook=hue status=configured" in out
    assert stdin_seen == "HUECANARY0123456789"
    assert not any("HUECANARY0123456789" in c for c in calls), calls
    assert any("HUE_ADMIN_USERNAME=nexus-hue-admin" in c for c in calls), calls


def test_hue_hook_reports_a_rotation_as_already_configured(tmp_path: Path) -> None:
    """get_or_create + set_password converges an existing account on the
    current Infisical value rather than leaving a stale hash."""
    out, _, _ = _run_hue_hook(tmp_path, seed_result="updated")
    assert "RESULT hook=hue status=already-configured" in out


def test_hue_hook_skips_when_the_password_is_missing() -> None:
    """Rendered, not executed: with no password there is nothing to seed."""
    script = render_hue_hook(_make_config(hue_admin_password=""), _make_env())
    assert script.strip() == 'echo "RESULT hook=hue status=skipped-not-ready"'


def test_hue_hook_skips_when_hue_never_answers(tmp_path: Path) -> None:
    out, _, _ = _run_hue_hook(tmp_path, ready_rc=1)
    assert "RESULT hook=hue status=skipped-not-ready" in out


def test_hue_hook_fails_on_an_unrecognisable_result(tmp_path: Path) -> None:
    """A seed that exits zero while printing nothing the hook recognises is
    a failure, not a success — the status must not be a by-product of the
    message."""
    out, _, _ = _run_hue_hook(tmp_path, seed_result="something-else")
    assert "RESULT hook=hue status=failed" in out


# ---------------------------------------------------------------------------
# PostgREST — the read-only role for requests without a token
# ---------------------------------------------------------------------------

_FAKE_DOCKER_POSTGREST = """#!/bin/sh
case "$*" in
  *pg_isready*) exit "$READY_RC" ;;
  *psql*) cat > "$FAKE_STDIN"; printf '%s\\n' "$PSQL_OUT"; exit "$PSQL_RC" ;;
esac
exit 9
"""


def _run_postgrest_hook(
    tmp_path: Path, *, ready_rc: int = 0, psql_rc: int = 0, psql_out: str = "first_time=t"
) -> tuple[str, str]:
    docker = tmp_path / "docker"
    docker.write_text(_FAKE_DOCKER_POSTGREST)
    docker.chmod(0o755)
    stdin_capture = tmp_path / "sql"
    script = render_postgrest_hook(_make_config(), _make_env())
    assert "-lt 60" in script
    done = subprocess.run(
        ["bash", "-s"],
        input="set -u\n" + script.replace("-lt 60", "-lt 1") + '\necho "next hook runs"\n',
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "FAKE_STDIN": str(stdin_capture),
            "READY_RC": str(ready_rc),
            "PSQL_RC": str(psql_rc),
            "PSQL_OUT": psql_out,
        },
        check=False,
    )
    assert "next hook runs" in done.stdout
    return done.stdout + done.stderr, stdin_capture.read_text() if stdin_capture.exists() else ""


@pytest.mark.parametrize(
    ("psql_rc", "psql_out", "status", "message"),
    [
        (0, "first_time=t", "configured", ""),
        (0, "first_time=f", "already-configured", ""),
        (3, "ERROR: permission denied", "failed", "ERROR: permission denied"),
        # psql can fail without a word, and exit zero without the expected line.
        (3, "", "failed", "(no output)"),
        (0, "", "failed", "(no output)"),
    ],
)
def test_postgrest_hook_reports_what_psql_did(
    tmp_path: Path, psql_rc: int, psql_out: str, status: str, message: str
) -> None:
    out, _ = _run_postgrest_hook(tmp_path, psql_rc=psql_rc, psql_out=psql_out)
    assert f"RESULT hook=postgrest status={status}\n" in out
    assert message in out


def test_postgrest_hook_skips_when_the_shared_postgres_is_not_there(tmp_path: Path) -> None:
    out, sql = _run_postgrest_hook(tmp_path, ready_rc=1)
    assert "RESULT hook=postgrest status=skipped-not-ready" in out
    assert not sql


def test_postgrest_role_can_only_read(tmp_path: Path) -> None:
    """Every GRANT in the SQL is a read, and all of it is one transaction."""
    _, sql = _run_postgrest_hook(tmp_path)
    grants = re.findall(r"GRANT (.+?) ON", sql)
    assert sorted(grants) == ["SELECT", "SELECT", "USAGE"]
    assert "CREATE ROLE web_anon NOLOGIN;" in sql
    assert sql.index("BEGIN;") < sql.index("CREATE ROLE") < sql.index("COMMIT;")
    # A lock held by someone else must not block the deploy.
    assert sql.index("BEGIN;") < sql.index("SET LOCAL lock_timeout") < sql.index("CREATE ROLE")


def test_postgrest_marker_is_not_one_of_the_rights(tmp_path: Path) -> None:
    """An operator who revokes every right must not get them back on a re-run."""
    _, sql = _run_postgrest_hook(tmp_path)
    assert "pg_default_acl" not in sql
    given = sql[sql.index("\\if :first_time") :]
    assert "COMMENT ON ROLE web_anon IS :'marker';" in given[: given.index("\\endif")]


def test_postgrest_does_not_default_to_the_superuser() -> None:
    compose = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "stacks/postgrest/docker-compose.yml").read_text()
    )["services"]["postgrest"]
    env = compose["environment"]
    assert env["PGRST_DB_ANON_ROLE"] == "${PGRST_DB_ANON_ROLE:-web_anon}"
    # The admin port serves /config with the database password in it.
    assert env["PGRST_ADMIN_SERVER_HOST"] == "127.0.0.1"
