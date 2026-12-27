"""Tests for nexus_deploy.service_env.

Snapshot tests for representative services + special-case tests
for the 6 quirks (SFTPGo fail-fast, Filestash bcrypt+jq+base64,
pg-ducklake SQL escape, SeaweedFS/Garage sidecar files, LakeFS
2-paths, Forgejo append-block idempotency).
"""

from __future__ import annotations

import dataclasses
import re
import stat
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from syrupy.assertion import SnapshotAssertion

from nexus_deploy.config import NexusConfig, service_host
from nexus_deploy.infisical import BootstrapEnv
from nexus_deploy.service_env import (
    _SPECS,
    ForgejoWorkspaceConfig,
    ServiceEnvError,
    _atomic_write,
    _bcrypt_password,
    _empty,
    _escape_sql,
    _format_env_line,
    _render_env_file_content,
    _render_filestash,
    _render_grafana,
    _render_lakefs,
    _render_pg_ducklake,
    _render_prometheus_remote_write_block,
    _render_seaweedfs,
    _render_sftpgo,
    _strip_forgejo_block,
    append_forgejo_workspace_block,
    render_all_env_files,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def full_config() -> NexusConfig:
    """A NexusConfig populated with every field — used as the
    snapshot baseline."""
    return NexusConfig(
        admin_username="admin",
        infisical_admin_password="infi-admin-pw",
        infisical_encryption_key="infi-enc-key",
        infisical_auth_secret="infi-auth-sec",
        infisical_db_password="infi-db-pw",
        portainer_admin_password="port-pw",
        kuma_admin_password="kuma-pw",
        grafana_admin_password="graf-pw",
        dagster_db_password="dagster-pw",
        kestra_admin_password="kestra-pw",
        kestra_db_password="kestra-db-pw",
        n8n_admin_password="n8n-pw",
        metabase_admin_password="meta-pw",
        superset_admin_password="superset-pw",
        superset_db_password="superset-db",
        superset_secret_key="superset-key",
        cloudbeaver_admin_password="cb-pw",
        meilisearch_master_key="meili-master-key-32chars-xxxxxxx",
        hedgedoc_session_secret="hedgedoc-session-32chars-xxxxxxx",
        hedgedoc_db_password="hedgedoc-db-pw",
        hedgedoc_admin_password="hedgedoc-admin-pw",
        planka_secret_key="planka-secret-64chars-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
        planka_db_password="planka-db-pw",
        planka_admin_password="planka-admin-pw",
        postgrest_jwt_secret="postgrest-jwt-64chars-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
        litellm_master_key="litellm-master-32chars-xxxxxxxxx",
        litellm_salt_key="litellm-salt-32chars-xxxxxxxxxxx",
        litellm_db_password="litellm-db-pw",
        lakekeeper_db_password="lakekeeper-db-pw",
        mlflow_db_password="mlflow-db-pw",
        cube_api_secret="cube-api-secret",
        datacontract_api_key="datacontract-api-key",
        duckdb_quack_token="duckdb-quack-token",
        apicurio_db_password="apicurio-db-pw",
        airflow_admin_password="airflow-admin-pw",
        airflow_db_password="airflow-db-pw",
        airflow_jwt_secret="airflow-jwt-secret",
        airflow_api_secret_key="airflow-api-secret-key",
        airflow_fernet_key="airflow-fernet-key",
        keycloak_db_password="keycloak-db-pw",
        keycloak_admin_password="keycloak-admin-pw",
        keycloak_bootstrap_password="keycloak-bootstrap-pw",
        langfuse_db_password="langfuse-db-pw",
        langfuse_clickhouse_password="langfuse-ch-pw",
        langfuse_redis_password="langfuse-redis-pw",
        langfuse_nextauth_secret="langfuse-nextauth-secret",
        langfuse_salt="langfuse-salt",
        langfuse_encryption_key="0123456789abcdef" * 4,
        langfuse_admin_password="langfuse-admin-pw",
        langfuse_public_key="pk-lf-00000000-0000-0000-0000-000000000001",
        langfuse_secret_key="sk-lf-00000000-0000-0000-0000-000000000002",
        qdrant_api_key="qdrant-api-key",
        questdb_pg_password="questdb-pg-pw",
        influxdb_admin_password="influxdb-admin-pw",
        influxdb_admin_token="influxdb-admin-token",
        neo4j_admin_password="neo4jAdminPw0123456789",
        cassandra_admin_password="cassandraAdminPw0123456789",
        hive_db_password="hiveDbPw0123456789",
        mindsdb_password="mindsdbAppPw0123456789",
        mindsdb_db_password="mindsdbDbPw0123456789",
        hue_secret_key="hueSecretKey01234567890123456789",
        hue_admin_password="hueAdminPw0123456789",
        hue_db_password="hueDbPw0123456789",
        nussknacker_admin_password="nussknacker-admin-pw",
        mongodb_root_password="mongodb-root-pw",
        mongodb_express_session_secret="mongodb-express-session-secret",
        temporal_db_password="temporal-db-pw",
        opensearch_admin_password="opensearch-admin-pw",
        marquez_db_password="marquez-db-pw",
        marquez_opensearch_password="marquez-os-pw",
        mage_admin_password="mage-pw",
        sftpgo_admin_password="sftpgo-admin",
        sftpgo_user_password="sftpgo-user",
        hoppscotch_db_password="hoppscotch-db",
        hoppscotch_jwt_secret="hoppscotch-jwt",
        hoppscotch_session_secret="hoppscotch-session",
        hoppscotch_encryption_key="hoppscotch-enc",
        meltano_db_password="meltano-pw",
        soda_db_password="soda-pw",
        evidence_db_password="evidence-pw",
        redpanda_admin_password="redpanda-pw",
        postgres_password="pg-pw",
        pgducklake_password="ducklake-pw",
        hetzner_s3_bucket_pgducklake="ducklake-bucket",
        timescaledb_password="timescaledb-pw",
        pgadmin_password="pgadmin-pw",
        prefect_db_password="prefect-pw",
        rustfs_root_password="rustfs-pw",
        seaweedfs_admin_password="seaweed-pw",
        garage_admin_token="garage-token",
        garage_rpc_secret="garage-rpc",
        lakefs_db_password="lakefs-db",
        lakefs_encrypt_secret="lakefs-enc",
        lakefs_admin_access_key="lakefs-key",
        lakefs_admin_secret_key="lakefs-sec",
        hetzner_s3_server="fsn1.your-objectstorage.com",
        hetzner_s3_region="fsn1",
        hetzner_s3_access_key="hetzner-access",
        hetzner_s3_secret_key="hetzner-secret",
        hetzner_s3_bucket_lakefs="lakefs-bucket",
        hetzner_s3_bucket_general="general-bucket",
        external_s3_endpoint="",
        external_s3_region="auto",
        external_s3_access_key="",
        external_s3_secret_key="",
        external_s3_bucket="",
        external_s3_label="External Storage",
        r2_data_endpoint="https://r2.cloudflare.com/account",
        r2_data_access_key="r2-access",
        r2_data_secret_key="r2-secret",
        r2_data_bucket="r2-bucket",
        filestash_admin_password="filestash-pw",
        windmill_admin_password="windmill-admin",
        windmill_db_password="windmill-db",
        windmill_superadmin_secret="windmill-super",
        openmetadata_admin_password="om-admin",
        openmetadata_db_password="om-db",
        openmetadata_airflow_password="om-airflow",
        openmetadata_fernet_key="om-fernet",
        gitea_admin_password="gitea-admin",
        gitea_user_password="gitea-user",
        gitea_db_password="gitea-db",
        forgejo_admin_password="forgejo-admin",
        forgejo_user_password="forgejo-user",
        forgejo_db_password="forgejo-db",
        forgejo_runner_secret="a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
        clickhouse_admin_password="ch-pw",
        wikijs_admin_password="wiki-admin",
        wikijs_db_password="wiki-db",
        woodpecker_agent_secret="wp-agent-sec",
        nocodb_admin_password="nocodb-admin",
        nocodb_db_password="nocodb-db",
        nocodb_jwt_secret="nocodb-jwt",
        dinky_admin_password="dinky-pw",
        appsmith_encryption_password="appsmith-enc-pw",
        appsmith_encryption_salt="appsmith-salt",
        dify_admin_password="dify-admin",
        dify_db_password="dify-db",
        dify_redis_password="dify-redis",
        dify_secret_key="dify-secret",
        dify_weaviate_api_key="dify-weaviate",
        dify_sandbox_api_key="dify-sandbox",
        dify_plugin_daemon_key="dify-daemon",
        dify_plugin_inner_api_key="dify-inner",
    )


@pytest.fixture
def full_env() -> BootstrapEnv:
    return BootstrapEnv(
        domain="example.com",
        admin_email="admin@example.com",
        forgejo_user_email="user@example.com",
        forgejo_user_username="user",
        forgejo_repo_owner="admin",
        repo_name="nexus-example-com-forgejo",
        om_principal_domain="example.com",
        woodpecker_forgejo_client="wp-client-id",
        woodpecker_forgejo_secret="wp-client-secret",
        ssh_private_key_base64="c2g6c2g6Cg==",
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_empty_treats_none_and_empty_string_alike() -> None:
    assert _empty(None) is True
    assert _empty("") is True
    assert _empty("x") is False
    assert _empty(" ") is False  # not stripped — matches the canonical layout


def test_escape_sql_doubles_single_quotes() -> None:
    assert _escape_sql("plain") == "plain"
    assert _escape_sql("a'b") == "a''b"
    assert _escape_sql("''") == "''''"


def test_format_env_line_no_quoting_newline_terminated() -> None:
    assert _format_env_line("KEY", "value") == "KEY=value\n"
    # Empty value still produces KEY=\n (matches the canonical layout `${VAR:-}`)
    assert _format_env_line("KEY", "") == "KEY=\n"


def test_render_env_file_content_in_dict_order() -> None:
    out = _render_env_file_content({"A": "1", "B": "2", "C": "3"})
    assert out == "A=1\nB=2\nC=3\n"


# ---------------------------------------------------------------------------
# Meilisearch — fail-fast guard
# ---------------------------------------------------------------------------


def test_meilisearch_raises_on_empty_master_key(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """R-guard: empty master key aborts the deploy with a fail-fast
    ServiceEnvError rather than silently writing MEILI_MASTER_KEY=''
    into the .env. Compose has MEILI_ENV=production, so Meilisearch
    would refuse to start and the container would restart-loop with
    a cryptic error — much harder to diagnose than a clear deploy-
    time abort pointing at the missing Tofu apply / Infisical sync."""
    from nexus_deploy.service_env import _render_meilisearch

    config = full_config.model_copy(update={"meilisearch_master_key": ""})
    with pytest.raises(ServiceEnvError, match="MEILI_MASTER_KEY"):
        _render_meilisearch(config, full_env)


# ---------------------------------------------------------------------------
# Grafana — prometheus.yml remote_write rendering (issue #607)
# ---------------------------------------------------------------------------
#
# Backwards-compatibility contract: when MONITORING_ENDPOINT or
# MONITORING_TOKEN is unset, prometheus.yml must contain a single
# "# remote_write disabled" comment (no remote_write block) so today's
# behaviour is preserved for every stack without Conductor enrolment.
# When BOTH are set, the rendered config must contain a valid
# remote_write block with Bearer auth, the (go_|process_|promhttp_)
# cardinality-drop relabel (Conductor #23 highest-pri defuse), and a
# tenant label. Sidecar is mode 0o644 (NOT 0o600) because it's
# bind-mounted into the non-root prometheus container — see the
# _is_0o644 test below for the full reasoning.


def test_grafana_remote_write_disabled_when_both_unset(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """No env vars → disabled comment, no remote_write block."""
    env = full_env  # full_env has neither monitoring_endpoint nor monitoring_token
    rendered = _render_grafana(full_config, env)
    sidecar = next((s for s in rendered.sidecars if s.relative_path == "prometheus.yml"), None)
    assert sidecar is not None
    assert "# remote_write disabled" in sidecar.content
    assert "remote_write:" not in sidecar.content


def test_grafana_remote_write_disabled_when_only_endpoint_set(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Endpoint without token → still disabled (no auth = no push).
    Both are required; partial config silently no-ops the push side."""
    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "monitoring_endpoint": "https://metrics.example.com",
        }
    )
    rendered = _render_grafana(full_config, env)
    sidecar = next(s for s in rendered.sidecars if s.relative_path == "prometheus.yml")
    assert "remote_write:" not in sidecar.content


def test_grafana_remote_write_disabled_when_only_token_set(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Token without endpoint → still disabled (no destination)."""
    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "monitoring_token": "fake-token-xxx",
        }
    )
    rendered = _render_grafana(full_config, env)
    sidecar = next(s for s in rendered.sidecars if s.relative_path == "prometheus.yml")
    assert "remote_write:" not in sidecar.content


def test_grafana_remote_write_block_when_both_set(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Happy path: endpoint + token → full remote_write block with
    /api/v1/write path, Bearer auth, cardinality-drop relabel, tenant
    label (defaulting to domain)."""
    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "monitoring_endpoint": "https://metrics.example.com",
            "monitoring_token": "fake-token-xxx",
        }
    )
    rendered = _render_grafana(full_config, env)
    sidecar = next(s for s in rendered.sidecars if s.relative_path == "prometheus.yml")
    content = sidecar.content
    assert "remote_write:" in content
    # url / credentials / replacement are emitted as JSON-quoted YAML
    # scalars so YAML-significant characters in operator-supplied
    # values (#, : , leading {/[) can't break the rendered config.
    assert '- url: "https://metrics.example.com/api/v1/write"' in content
    assert "type: Bearer" in content
    assert 'credentials: "fake-token-xxx"' in content
    # Cardinality defuse — Conductor #23 highest-priority.
    assert "(go_|process_|promhttp_).*" in content
    assert "action: drop" in content
    # Tenant label defaults to domain when tenant_id is unset.
    assert "target_label: tenant" in content
    assert 'replacement: "example.com"' in content


def _prometheus_yml(config: NexusConfig, env: BootstrapEnv, **overrides: str) -> str:
    env = replace(
        env,
        monitoring_endpoint="https://metrics.example.com",
        monitoring_token="fake-token",
        **overrides,
    )
    sidecars = _render_grafana(config, env).sidecars
    return next(s for s in sidecars if s.relative_path == "prometheus.yml").content


def test_grafana_summary_mode_pushes_only_the_summary(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The rules are loaded from where compose mounts them, and every
    series they record passes the only filter in front of the push."""
    config = yaml.safe_load(_prometheus_yml(full_config, full_env, monitoring_mode="summary"))

    grafana = REPO_ROOT / "stacks" / "grafana"
    compose = yaml.safe_load((grafana / "docker-compose.yml").read_text())
    mounts = dict(v.split(":")[:2] for v in compose["services"]["prometheus"]["volumes"])
    assert config["rule_files"] == [mounts["./summary-rules.yml"]]

    [target] = config["remote_write"]
    assert target["authorization"]["credentials"] == "fake-token"
    assert target["metadata_config"] == {"send": False}
    keep, tenant = target["write_relabel_configs"]
    assert keep["action"] == "keep"
    assert keep["source_labels"] == ["__name__"]
    assert tenant["target_label"] == "tenant"

    [group] = yaml.safe_load((grafana / "summary-rules.yml").read_text())["groups"]
    assert group["interval"] == "5m"
    names = [rule["record"] for rule in group["rules"]]
    assert len(names) == len(set(names))
    assert [n for n in names if not re.fullmatch(keep["regex"], n)] == []
    for raw in ("node_cpu_seconds_total", "container_last_seen", "up"):
        assert not re.fullmatch(keep["regex"], raw)


def test_grafana_summary_counts_across_the_edge_of_a_window() -> None:
    """A window that counts events reaches one scrape further back than the
    previous evaluation, or an event between the two windows is lost."""

    def seconds(duration: str) -> int:
        minutes, secs = re.fullmatch(r"(?:(\d+)m)?(?:(\d+)s)?", duration).groups()  # type: ignore[union-attr]
        return int(minutes or 0) * 60 + int(secs or 0)

    grafana = REPO_ROOT / "stacks" / "grafana"
    template = yaml.safe_load((grafana / "prometheus.yml.template").read_text())
    scrape = seconds(template["global"]["scrape_interval"])
    [group] = yaml.safe_load((grafana / "summary-rules.yml").read_text())["groups"]
    windows = [
        window
        for rule in group["rules"]
        for window in re.findall(r"(?:increase|resets)\([^\[]*\[([^\]]+)\]", rule["expr"])
    ]
    assert len(windows) == 3
    for window in windows:
        length, step = window.split(":")
        assert seconds(step) == scrape
        assert seconds(length) == seconds(group["interval"]) + scrape


def test_grafana_full_mode_is_the_default(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    unset = _prometheus_yml(full_config, full_env)
    assert unset == _prometheus_yml(full_config, full_env, monitoring_mode="full")
    assert "rule_files" not in yaml.safe_load(unset)
    assert "summary" not in unset


def test_grafana_unknown_monitoring_mode_aborts(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    with pytest.raises(ServiceEnvError, match="MONITORING_MODE"):
        _prometheus_yml(full_config, full_env, monitoring_mode="sumary")


def test_grafana_tenant_id_overrides_domain_when_set(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Conductor can pin a different tenant_id (e.g. class-id) — the
    renderer must use it instead of falling back to domain."""
    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "monitoring_endpoint": "https://metrics.example.com",
            "monitoring_token": "fake-token",
            "tenant_id": "class-2026-spring-cohort-a",
        }
    )
    rendered = _render_grafana(full_config, env)
    sidecar = next(s for s in rendered.sidecars if s.relative_path == "prometheus.yml")
    assert 'replacement: "class-2026-spring-cohort-a"' in sidecar.content
    assert 'replacement: "example.com"' not in sidecar.content


def test_grafana_trailing_slash_on_endpoint_is_stripped(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Operator might paste https://metrics.example.com/ with a slash.
    The renderer must not produce //api/v1/write (would 404)."""
    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "monitoring_endpoint": "https://metrics.example.com/",
            "monitoring_token": "fake-token",
        }
    )
    rendered = _render_grafana(full_config, env)
    sidecar = next(s for s in rendered.sidecars if s.relative_path == "prometheus.yml")
    assert '- url: "https://metrics.example.com/api/v1/write"' in sidecar.content
    assert "//api/v1/write" not in sidecar.content


def test_grafana_prometheus_sidecar_mode_is_0o644(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Mode must be 0o644: this file is bind-mounted into the
    prometheus container which runs as a non-root UID (65534 in
    prom/prometheus 2.x+). A stricter mode like 0o600 owned by the
    host deploy user would lock the container's prometheus process
    out of its own config and the container would fail to start with
    "permission denied". The token-in-cleartext concern is offset by
    the host-access barrier (SSH behind CF Tunnel + email OTP) +
    the token's redundant presence in Infisical + Actions secrets."""
    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "monitoring_endpoint": "https://metrics.example.com",
            "monitoring_token": "fake-token",
        }
    )
    rendered = _render_grafana(full_config, env)
    sidecar = next(s for s in rendered.sidecars if s.relative_path == "prometheus.yml")
    assert sidecar.mode == 0o644


def test_grafana_raises_when_template_placeholder_missing(
    full_config: NexusConfig, full_env: BootstrapEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SAFETY: if the prometheus.yml.template is edited and the
    {{ REMOTE_WRITE_BLOCK }} placeholder gets removed/renamed,
    str.replace silently no-ops — the rendered prometheus.yml would
    contain no remote_write block even when the operator has set
    MONITORING_ENDPOINT + MONITORING_TOKEN expecting metrics to flow.
    Renderer must fail-fast with a clear ServiceEnvError pointing at
    the template so the deploy aborts instead of silently dropping
    monitoring data."""
    import nexus_deploy.service_env as svc_env

    # Monkey-patch the template loader to return a template WITHOUT
    # the placeholder — simulates an operator who hand-edited the
    # file and accidentally stripped the marker line.
    monkeypatch.setattr(
        svc_env,
        "_load_prometheus_template",
        lambda: "global:\n  scrape_interval: 15s\n# (placeholder accidentally removed)\n",
    )
    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "monitoring_endpoint": "https://metrics.example.com",
            "monitoring_token": "fake-token",
        }
    )
    with pytest.raises(ServiceEnvError, match="REMOTE_WRITE_BLOCK"):
        _render_grafana(full_config, env)


def test_grafana_remote_write_block_unit_no_tenant_falls_back_empty() -> None:
    """Edge case unit-test on the helper: when BOTH tenant_id and
    domain are None, the tenant replacement field is an empty string
    (operator misconfig — would still write but show up as `tenant=`
    in vmauth, easy to spot in Grafana). Pass-through, not aborted."""
    e = BootstrapEnv(
        monitoring_endpoint="https://metrics.example.com",
        monitoring_token="fake-token",
        # domain explicitly None, tenant_id None
    )
    block = _render_prometheus_remote_write_block(e)
    # JSON-quoted empty string: "" — still valid YAML, no spoof risk.
    assert 'replacement: ""\n' in block


def test_grafana_remote_write_block_yaml_quotes_dangerous_chars() -> None:
    """Operator-supplied values may contain YAML-significant chars
    (#, ': ', leading {/[, backslashes, quotes). Each must be emitted
    as a JSON-quoted YAML scalar so the rendered prometheus.yml stays
    valid no matter what's in the secrets. Without this, Prometheus
    would refuse to start with a parse error pointing at our generated
    file — operator-debugging-nightmare territory.

    Pins the invariant against any future refactor that switches back
    to bare string interpolation."""
    import json as _json

    e = BootstrapEnv(
        monitoring_endpoint="https://metrics.example.com/api: hello # comment",
        monitoring_token='evil"token\\with{leading-brace',
        tenant_id="weird: tenant #with comment",
    )
    block = _render_prometheus_remote_write_block(e)
    # JSON quoting is the contract — every problematic value is wrapped
    # in "..." with proper escaping. Verify by parsing the JSON-quoted
    # field back and confirming the original value round-trips.
    for line in block.splitlines():
        stripped = line.strip()
        if stripped.startswith("- url:"):
            quoted = stripped[len("- url:") :].strip()
            # Round-trip via json.loads — would raise if the YAML
            # scalar wasn't a valid JSON string.
            value = _json.loads(quoted)
            assert "api: hello # comment" in value
        elif stripped.startswith("credentials:"):
            quoted = stripped[len("credentials:") :].strip()
            value = _json.loads(quoted)
            assert value == 'evil"token\\with{leading-brace'
        elif stripped.startswith("replacement:"):
            quoted = stripped[len("replacement:") :].strip()
            value = _json.loads(quoted)
            assert value == "weird: tenant #with comment"


# ---------------------------------------------------------------------------
# HedgeDoc — fail-fast guard + domain composition
# ---------------------------------------------------------------------------


def test_hedgedoc_raises_on_empty_session_secret(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Empty session secret silently produces insecure sessions
    (container starts, all session cookies are signed with empty
    HMAC key — anyone can forge). Abort at deploy time instead."""
    from nexus_deploy.service_env import _render_hedgedoc

    config = full_config.model_copy(update={"hedgedoc_session_secret": ""})
    with pytest.raises(ServiceEnvError, match="HEDGEDOC_SESSION_SECRET"):
        _render_hedgedoc(config, full_env)


def test_hedgedoc_raises_on_empty_db_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Empty DB password crashes the Postgres container init on
    first start with a cryptic auth-failed log. Abort at deploy
    time with a clear error pointing at the missing Tofu apply."""
    from nexus_deploy.service_env import _render_hedgedoc

    config = full_config.model_copy(update={"hedgedoc_db_password": ""})
    with pytest.raises(ServiceEnvError, match="HEDGEDOC_DB_PASSWORD"):
        _render_hedgedoc(config, full_env)


def test_hedgedoc_raises_lists_all_missing_at_once(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """If all four required secrets are missing, the error message
    names all four so the operator does one Tofu apply + spin-up
    cycle instead of iterating one missing-secret at a time."""
    from nexus_deploy.service_env import _render_hedgedoc

    config = full_config.model_copy(
        update={
            "hedgedoc_session_secret": "",
            "hedgedoc_db_password": "",
            "hedgedoc_admin_password": "",
        }
    )
    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "admin_email": "",
        }
    )
    # Error message uses the Infisical key names so operators
    # grepping for the failure find the secret directly without
    # having to translate between renderer-internal vs Infisical
    # naming.
    with pytest.raises(
        ServiceEnvError,
        match=(
            r"HEDGEDOC_SESSION_SECRET.*HEDGEDOC_DB_PASSWORD.*"
            r"HEDGEDOC_PASSWORD.*HEDGEDOC_USERNAME"
        ),
    ):
        _render_hedgedoc(config, env)


def test_hedgedoc_raises_on_empty_admin_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Empty admin password (Infisical /hedgedoc/HEDGEDOC_PASSWORD)
    with CMD_ALLOW_EMAIL_REGISTER=false would leave HedgeDoc with
    no way to log in — the only seedable account is the one this
    renderer feeds. Fail fast at deploy time so the operator runs
    the Tofu sync before the container comes up locked-out."""
    from nexus_deploy.service_env import _render_hedgedoc

    config = full_config.model_copy(update={"hedgedoc_admin_password": ""})
    with pytest.raises(ServiceEnvError, match="HEDGEDOC_PASSWORD"):
        _render_hedgedoc(config, full_env)


def test_hedgedoc_raises_on_empty_admin_email(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Empty admin_email (BootstrapEnv → Infisical
    /hedgedoc/HEDGEDOC_USERNAME) means the services-configure hook
    would try to seed a user with an empty email — manage_users CLI
    would reject it. Surface upstream instead of letting the deploy
    go red later."""
    from nexus_deploy.service_env import _render_hedgedoc

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "admin_email": "",
        }
    )
    with pytest.raises(ServiceEnvError, match="HEDGEDOC_USERNAME"):
        _render_hedgedoc(full_config, env)


def test_hedgedoc_renders_domain_from_bootstrap_env(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """HEDGEDOC_DOMAIN must be derived from BootstrapEnv (subdomain
    'hedgedoc' + DOMAIN via service_host). HedgeDoc bakes the domain
    into absolute URLs (image attachments, OAuth callback links) at
    container-start time — wrong value breaks all share links.

    Admin email + password are NOT rendered to .env (the
    docker-compose doesn't reference them and the
    services-configure hook reads them straight from NexusConfig /
    BootstrapEnv) — the guard checks them for non-emptyness only.
    """
    from nexus_deploy.service_env import _render_hedgedoc

    rendered = _render_hedgedoc(full_config, full_env)
    assert rendered.env_vars["HEDGEDOC_DOMAIN"] == "hedgedoc.example.com"
    assert rendered.env_vars["HEDGEDOC_SESSION_SECRET"]
    assert rendered.env_vars["HEDGEDOC_DB_PASSWORD"]
    # Admin email + password deliberately NOT in rendered .env
    # (dead vars — nothing consumes them).
    assert "HEDGEDOC_ADMIN_EMAIL" not in rendered.env_vars
    assert "HEDGEDOC_ADMIN_PASSWORD" not in rendered.env_vars


def test_hedgedoc_domain_respects_subdomain_separator(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Multi-tenant forks set subdomain_separator='-' to get flat
    subdomains (hedgedoc-user1.example.com). The renderer must use
    service_host so it picks up that override."""
    from nexus_deploy.service_env import _render_hedgedoc

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "subdomain_separator": "-",
        }
    )
    rendered = _render_hedgedoc(full_config, env)
    assert rendered.env_vars["HEDGEDOC_DOMAIN"] == "hedgedoc-example.com"


# ---------------------------------------------------------------------------
# Planka — fail-fast guard + base-URL composition + admin seeding
# ---------------------------------------------------------------------------


def test_planka_raises_on_empty_secret_key(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Empty SECRET_KEY means Planka can't sign sessions/tokens —
    logins silently fail. Abort at deploy time instead."""
    from nexus_deploy.service_env import _render_planka

    config = full_config.model_copy(update={"planka_secret_key": ""})
    with pytest.raises(ServiceEnvError, match="PLANKA_SECRET_KEY"):
        _render_planka(config, full_env)


def test_planka_raises_on_empty_db_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Empty DB password crashes the dedicated Postgres init on first
    start. Abort at deploy time with a clear error."""
    from nexus_deploy.service_env import _render_planka

    config = full_config.model_copy(update={"planka_db_password": ""})
    with pytest.raises(ServiceEnvError, match="PLANKA_DB_PASSWORD"):
        _render_planka(config, full_env)


def test_planka_raises_on_empty_admin_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Empty admin password (Infisical /planka/PLANKA_PASSWORD) means
    the seeded admin account has no usable password — and CF Access at
    the edge isn't the in-app identity. Fail fast."""
    from nexus_deploy.service_env import _render_planka

    config = full_config.model_copy(update={"planka_admin_password": ""})
    with pytest.raises(ServiceEnvError, match="PLANKA_PASSWORD"):
        _render_planka(config, full_env)


def test_planka_raises_on_empty_admin_email(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Empty admin_email → DEFAULT_ADMIN_EMAIL unset → Planka seeds no
    admin at all on first boot. Surface upstream."""
    from nexus_deploy.service_env import _render_planka

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "admin_email": "",
        }
    )
    with pytest.raises(ServiceEnvError, match="PLANKA_USERNAME"):
        _render_planka(full_config, env)


def test_planka_raises_lists_all_missing_at_once(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """All four required secrets missing → one error naming all four so
    the operator does a single Tofu apply + spin-up cycle."""
    from nexus_deploy.service_env import _render_planka

    config = full_config.model_copy(
        update={
            "planka_secret_key": "",
            "planka_db_password": "",
            "planka_admin_password": "",
        }
    )
    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "admin_email": "",
        }
    )
    with pytest.raises(
        ServiceEnvError,
        match=(
            r"PLANKA_SECRET_KEY.*PLANKA_DB_PASSWORD.*"
            r"PLANKA_PASSWORD.*PLANKA_USERNAME"
        ),
    ):
        _render_planka(config, env)


def test_planka_renders_base_url_and_admin_from_env(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """BASE_URL is the absolute https URL (Planka bakes it into links +
    secure-cookie flags). Admin email comes from BootstrapEnv,
    username from config.admin_username, password + secret from config.
    """
    from nexus_deploy.service_env import _render_planka

    rendered = _render_planka(full_config, full_env)
    assert rendered.env_vars["PLANKA_BASE_URL"] == "https://planka.example.com"
    assert rendered.env_vars["PLANKA_SECRET_KEY"]
    assert rendered.env_vars["PLANKA_DB_PASSWORD"]
    assert rendered.env_vars["PLANKA_ADMIN_EMAIL"] == "admin@example.com"
    assert rendered.env_vars["PLANKA_ADMIN_PASSWORD"] == "planka-admin-pw"
    assert rendered.env_vars["PLANKA_ADMIN_USERNAME"] == "admin"


def test_planka_admin_username_falls_back_to_nexus(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """When admin_username is unset, PLANKA_ADMIN_USERNAME falls back to
    'nexus' (the Tofu default) rather than the predictable 'admin' —
    see issue #626."""
    from nexus_deploy.service_env import _render_planka

    config = full_config.model_copy(update={"admin_username": None})
    rendered = _render_planka(config, full_env)
    assert rendered.env_vars["PLANKA_ADMIN_USERNAME"] == "nexus"


def test_planka_base_url_respects_subdomain_separator(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Multi-tenant forks set subdomain_separator='-' for flat
    subdomains (planka-example.com). The renderer must use service_host
    so it picks up that override."""
    from nexus_deploy.service_env import _render_planka

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "subdomain_separator": "-",
        }
    )
    rendered = _render_planka(full_config, env)
    assert rendered.env_vars["PLANKA_BASE_URL"] == "https://planka-example.com"


# ---------------------------------------------------------------------------
# PostgREST — fail-fast guard + JWT-secret + shared-postgres-password
# ---------------------------------------------------------------------------


def test_postgrest_raises_on_empty_jwt_secret(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Empty POSTGREST_JWT_SECRET means JWT verification falls back to
    an unstable default — broken-but-silent auth. Surface at deploy
    time."""
    from nexus_deploy.service_env import _render_postgrest

    config = full_config.model_copy(update={"postgrest_jwt_secret": ""})
    with pytest.raises(ServiceEnvError, match="POSTGREST_JWT_SECRET"):
        _render_postgrest(config, full_env)


def test_postgrest_raises_on_empty_postgres_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """PostgREST points at the shared `postgres` stack — without its
    password the connection string is unusable and the container can't
    introspect the schema. Hard-fail at render time."""
    from nexus_deploy.service_env import _render_postgrest

    config = full_config.model_copy(update={"postgres_password": ""})
    with pytest.raises(ServiceEnvError, match="POSTGRES_PASSWORD"):
        _render_postgrest(config, full_env)


def test_postgrest_raises_lists_all_missing_at_once(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Both secrets missing → one error naming both so a single
    `tofu apply` + spin-up cycle clears them."""
    from nexus_deploy.service_env import _render_postgrest

    config = full_config.model_copy(
        update={
            "postgrest_jwt_secret": "",
            "postgres_password": "",
        }
    )
    with pytest.raises(
        ServiceEnvError,
        match=r"POSTGREST_JWT_SECRET.*POSTGRES_PASSWORD",
    ):
        _render_postgrest(config, full_env)


def test_postgrest_renders_jwt_and_postgres_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Happy path: both secrets pipe through verbatim. PostgREST's
    compose interpolates them into PGRST_DB_URI + PGRST_JWT_SECRET."""
    from nexus_deploy.service_env import _render_postgrest

    rendered = _render_postgrest(full_config, full_env)
    assert rendered.env_vars["POSTGRES_PASSWORD"] == full_config.postgres_password
    assert rendered.env_vars["POSTGREST_JWT_SECRET"] == full_config.postgrest_jwt_secret


# ---------------------------------------------------------------------------
# LiteLLM Proxy — fail-fast guard + config.yaml sidecar
# ---------------------------------------------------------------------------


def test_litellm_raises_on_empty_master_key(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Empty master key means LiteLLM either rejects every request
    (no auth gate at all) or accepts every request unauthenticated
    depending on version — either way a silent security failure."""
    from nexus_deploy.service_env import _render_litellm

    config = full_config.model_copy(update={"litellm_master_key": ""})
    with pytest.raises(ServiceEnvError, match="LITELLM_MASTER_KEY"):
        _render_litellm(config, full_env)


def test_litellm_raises_on_empty_salt_key(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """Empty salt key means derived keys in DB can't be verified —
    UI logins fail with a generic 'invalid key' that points nowhere."""
    from nexus_deploy.service_env import _render_litellm

    config = full_config.model_copy(update={"litellm_salt_key": ""})
    with pytest.raises(ServiceEnvError, match="LITELLM_SALT_KEY"):
        _render_litellm(config, full_env)


def test_litellm_raises_lists_all_missing_at_once(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """All three secrets missing → error names all three so the
    operator does one Tofu apply + spin-up cycle to fix them all."""
    from nexus_deploy.service_env import _render_litellm

    config = full_config.model_copy(
        update={
            "litellm_master_key": "",
            "litellm_salt_key": "",
            "litellm_db_password": "",
        }
    )
    with pytest.raises(
        ServiceEnvError,
        match=r"LITELLM_MASTER_KEY.*LITELLM_SALT_KEY.*LITELLM_DB_PASSWORD",
    ):
        _render_litellm(config, full_env)


def test_litellm_emits_config_yaml_sidecar(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """config.yaml sidecar carries the model routing table. Must:
    - exist
    - declare at least one model (gpt-3.5-turbo → Ollama starter)
    - reference the master key via env-var (NOT inline the secret)
    - point at the in-stack Ollama at the docker-network hostname"""
    from nexus_deploy.service_env import _render_litellm

    rendered = _render_litellm(full_config, full_env)
    sidecar = next((s for s in rendered.sidecars if s.relative_path == "config.yaml"), None)
    assert sidecar is not None
    content = sidecar.content
    assert "model_list:" in content
    assert "model_name: gpt-3.5-turbo" in content
    assert "model: ollama/llama3" in content
    assert "api_base: http://ollama:11434" in content
    # Master key MUST be env-var-referenced, never inline — operator
    # rotates the secret by Tofu-applying + Infisical-pushing, not
    # by editing the rendered file.
    assert "master_key: os.environ/LITELLM_MASTER_KEY" in content
    master_key = full_config.litellm_master_key or ""
    assert master_key  # fixture has it set
    assert master_key not in content


def test_litellm_admin_username_falls_back_to_the_shared_default(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """LITELLM_UI_USERNAME still gets a value when admin_username is
    unset -- the UI login form needs a username field -- but it must be
    the shared default, not a local literal.

    It used to be a hardcoded 'admin' here, one of three sites that
    disagreed with Terraform's 'nexus' (#780).
    """
    from nexus_deploy.config import DEFAULT_ADMIN_USERNAME
    from nexus_deploy.service_env import _render_litellm

    config = full_config.model_copy(update={"admin_username": None})
    rendered = _render_litellm(config, full_env)
    assert rendered.env_vars["LITELLM_UI_USERNAME"] == DEFAULT_ADMIN_USERNAME


def test_litellm_env_vars_include_all_three_secrets(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The compose substitutes LITELLM_MASTER_KEY (auth),
    LITELLM_SALT_KEY (DB-hash), LITELLM_DB_PASSWORD (Postgres) —
    each must reach the rendered .env."""
    from nexus_deploy.service_env import _render_litellm

    rendered = _render_litellm(full_config, full_env)
    assert rendered.env_vars["LITELLM_MASTER_KEY"] == full_config.litellm_master_key
    assert rendered.env_vars["LITELLM_SALT_KEY"] == full_config.litellm_salt_key
    assert rendered.env_vars["LITELLM_DB_PASSWORD"] == full_config.litellm_db_password


def test_litellm_accepts_injected_template_overrides_loader(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """When render_all_env_files passes ``litellm_config_template``,
    the renderer must use it verbatim instead of reading from disk —
    same dispatch pattern as Grafana's prometheus_template. Without
    this, multi-tenant forks or test fixtures with a custom
    stacks_dir would silently render from the repo-checkout template
    instead of theirs."""
    from nexus_deploy.service_env import _render_litellm

    injected = "# CUSTOM TEMPLATE INJECTED\nmodel_list: []\n"
    rendered = _render_litellm(full_config, full_env, litellm_config_template=injected)
    sidecar = next(s for s in rendered.sidecars if s.relative_path == "config.yaml")
    assert sidecar.content == injected
    assert "CUSTOM TEMPLATE INJECTED" in sidecar.content


# ---------------------------------------------------------------------------
# Lakekeeper — fail-fast guard + domain composition
# ---------------------------------------------------------------------------


def test_lakekeeper_raises_on_empty_db_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Empty DB password crashes the dedicated Postgres init on
    first start with a cryptic auth-failed log → Lakekeeper's
    bootstrap container loops on `migrate`. Abort at deploy time
    with a clear error pointing at the missing Tofu apply."""
    from nexus_deploy.service_env import _render_lakekeeper

    config = full_config.model_copy(update={"lakekeeper_db_password": ""})
    with pytest.raises(ServiceEnvError, match="LAKEKEEPER_DB_PASSWORD"):
        _render_lakekeeper(config, full_env)


# ---------------------------------------------------------------------------
# Temporal — one secret, fail-fast, owner-only file
# ---------------------------------------------------------------------------


def test_temporal_renders_only_the_db_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """One key. The compose file reads exactly TEMPORAL_DB_PASSWORD, in three
    containers; pinned so a second value cannot arrive without its own guard."""
    from nexus_deploy.service_env import _render_temporal

    rendered = _render_temporal(full_config, full_env)
    assert rendered.env_vars == {"TEMPORAL_DB_PASSWORD": "temporal-db-pw"}


def test_temporal_env_file_is_owner_only(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """0o600: the value is the superuser password of temporal-db."""
    from nexus_deploy.service_env import _render_temporal

    assert _render_temporal(full_config, full_env).mode == 0o600


def test_temporal_raises_on_empty_db_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The compose's `${TEMPORAL_DB_PASSWORD:?}` would stop the stack too, but
    with an interpolation error; failing here names the tofu output."""
    from nexus_deploy.service_env import _render_temporal

    config = full_config.model_copy(update={"temporal_db_password": ""})
    with pytest.raises(ServiceEnvError, match="TEMPORAL_DB_PASSWORD"):
        _render_temporal(config, full_env)


def test_temporal_is_registered_for_env_rendering() -> None:
    """A renderer nobody dispatches never writes the .env, and every
    container in the stack then refuses to start on the `:?` guard."""
    from nexus_deploy.service_env import _SPECS, _render_temporal

    specs = {spec.service_name: spec for spec in _SPECS}
    assert "temporal" in specs
    assert specs["temporal"].render is _render_temporal
    assert specs["temporal"].enabled_check(["temporal"]) is True
    assert specs["temporal"].enabled_check(["mlflow"]) is False


# ---------------------------------------------------------------------------
# MLflow — fail-fast guard, hostname, and the R2 block
# ---------------------------------------------------------------------------


def test_mlflow_raises_on_empty_db_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Same failure shape as Lakekeeper: an empty password crashes the
    dedicated Postgres init on first start with a cryptic auth-failed log,
    and the tracking server then restart-loops against a database that never
    came up. Abort at deploy time instead, pointing at the Tofu apply."""
    from nexus_deploy.service_env import _render_mlflow

    config = full_config.model_copy(update={"mlflow_db_password": ""})
    with pytest.raises(ServiceEnvError, match="MLFLOW_DB_PASSWORD"):
        _render_mlflow(config, full_env)


def test_mlflow_renders_domain_from_bootstrap_env(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """MLFLOW_DOMAIN is load-bearing, not cosmetic.

    It reaches `--allowed-hosts`, and MLflow 3.x answers an unlisted Host with
    a flat 403. An empty value there locks the browser out of a server that is
    otherwise healthy, so this pins that the variable is actually composed.
    """
    from nexus_deploy.service_env import _render_mlflow

    rendered = _render_mlflow(full_config, full_env)
    assert rendered.env_vars["MLFLOW_DOMAIN"] == "mlflow.example.com"


def test_mlflow_domain_respects_subdomain_separator(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Multi-tenant forks use a flat subdomain, and the allow-list must match
    whichever hostname the tunnel actually serves."""
    from nexus_deploy.service_env import _render_mlflow

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "subdomain_separator": "-",
        }
    )
    rendered = _render_mlflow(full_config, env)
    assert rendered.env_vars["MLFLOW_DOMAIN"] == "mlflow-example.com"


@pytest.mark.parametrize(
    "field",
    ["r2_data_endpoint", "r2_data_access_key", "r2_data_secret_key", "r2_data_bucket"],
)
def test_mlflow_raises_on_incomplete_r2(
    full_config: NexusConfig, full_env: BootstrapEnv, field: str
) -> None:
    """Any one missing R2 value must stop the deploy, not render an empty one.

    The failure this prevents is late and misattributed. An empty bucket gives
    `--artifacts-destination s3:///mlflow`, which the tracking server accepts
    at startup: /health answers, the UI loads, experiments and metrics work,
    and only the first artifact upload fails -- by which time the deploy has
    reported success and the notebook looks at fault.

    Parametrised over all four because a guard that only checks the bucket
    would pass this test while leaving the other three able to render empty.
    """
    from nexus_deploy.service_env import _render_mlflow

    config = full_config.model_copy(update={field: ""})
    with pytest.raises(ServiceEnvError, match="R2"):
        _render_mlflow(config, full_env)


def test_mlflow_carries_the_r2_block(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """Unlike Lakekeeper's, this renderer DOES put R2 in the env file.

    Lakekeeper keeps its credentials out because a warehouse carries its own
    storage profile, set over the management API by a hook. MLflow has no such
    API -- it reads the artifact store at startup -- so the values must reach
    the container through the env file, following the Unity Catalog pattern.

    Asserted because the difference is easy to "tidy up" into consistency with
    the neighbouring renderer, and the result would be a server that starts,
    answers /health, and fails on the first artifact upload.
    """
    from nexus_deploy.service_env import _render_mlflow

    rendered = _render_mlflow(full_config, full_env)
    for key in ("R2_ENDPOINT", "R2_ACCESS_KEY", "R2_SECRET_KEY", "R2_BUCKET"):
        assert rendered.env_vars.get(key), f"{key} missing from the MLflow env file"


# ---------------------------------------------------------------------------
# Airflow — required secrets, admin identity, base URL, file mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    [
        "airflow_admin_password",
        "airflow_db_password",
        "airflow_jwt_secret",
        "airflow_api_secret_key",
        "airflow_fernet_key",
    ],
)
def test_airflow_raises_on_each_empty_secret(
    full_config: NexusConfig, full_env: BootstrapEnv, field: str
) -> None:
    """Each of the five must stop the deploy on its own.

    Parametrised because a guard that only checked the password would pass a
    single test while letting an empty JWT secret through — and an empty JWT
    secret is the one that fails late: Airflow starts, the UI works, and only
    the first task is rejected by the Execution API.
    """
    from nexus_deploy.service_env import _render_airflow

    config = full_config.model_copy(update={field: ""})
    with pytest.raises(ServiceEnvError, match=field):
        _render_airflow(config, full_env)


def test_airflow_raises_on_empty_admin_email(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """FAB's `users create` requires an email, so airflow-init would exit
    non-zero and `service_completed_successfully` would hold back every other
    Airflow container. Fail at render time with the cause instead."""
    from nexus_deploy.service_env import _render_airflow

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "admin_email": "",
        }
    )
    with pytest.raises(ServiceEnvError, match="ADMIN_EMAIL"):
        _render_airflow(full_config, env)


def test_airflow_raises_on_empty_domain(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """`service_host` returns the bare prefix for an empty domain, so the base
    URL would render as `https://airflow`. That is non-empty, so the compose
    file's `:?` accepts it and the API server starts healthy — with every link
    and redirect it builds pointing at a hostname no browser resolves."""
    from nexus_deploy.service_env import _render_airflow

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "domain": "",
        }
    )
    with pytest.raises(ServiceEnvError, match="DOMAIN"):
        _render_airflow(full_config, env)


def test_airflow_renders_every_variable_the_compose_file_requires(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The compose file reads these with `${VAR:?}` or inside airflow-init's
    script; a renamed key here would stop `docker compose up` on the server.
    Asserted against the compose file itself so the two cannot drift."""
    import re
    from pathlib import Path

    from nexus_deploy.service_env import _render_airflow

    compose = (
        Path(__file__).resolve().parents[2] / "stacks" / "airflow" / "docker-compose.yml"
    ).read_text()
    read_by_compose = set(re.findall(r"\$\$?\{?(AIRFLOW_[A-Z_]+)", compose))
    rendered = _render_airflow(full_config, full_env)
    assert read_by_compose, "no AIRFLOW_* variables found in the compose file"
    missing = read_by_compose - set(rendered.env_vars)
    assert not missing, f"compose reads {sorted(missing)} but _render_airflow does not write them"
    assert all(rendered.env_vars[k] for k in read_by_compose)


def test_airflow_admin_identity_and_base_url(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Username follows ADMIN_USERNAME, the same value Infisical shows under
    `airflow/AIRFLOW_USERNAME`; the base URL is the public https hostname."""
    from nexus_deploy.service_env import _render_airflow

    rendered = _render_airflow(full_config, full_env)
    assert rendered.env_vars["AIRFLOW_ADMIN_USERNAME"] == "admin"
    assert rendered.env_vars["AIRFLOW_ADMIN_EMAIL"] == "admin@example.com"
    assert rendered.env_vars["AIRFLOW_BASE_URL"] == "https://airflow.example.com"


def test_airflow_base_url_respects_subdomain_separator(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_airflow

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "subdomain_separator": "-",
        }
    )
    rendered = _render_airflow(full_config, env)
    assert rendered.env_vars["AIRFLOW_BASE_URL"] == "https://airflow-example.com"


def test_airflow_env_file_is_owner_only(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """The file holds the admin password and the Fernet key in cleartext."""
    from nexus_deploy.service_env import _render_airflow

    assert _render_airflow(full_config, full_env).mode == 0o600


# ---------------------------------------------------------------------------
# Langfuse — fail-fast guards, key shape, public URL, R2 block, file mode
# ---------------------------------------------------------------------------

_LANGFUSE_SECRET_FIELDS = [
    ("langfuse_db_password", "LANGFUSE_DB_PASSWORD"),
    ("langfuse_clickhouse_password", "LANGFUSE_CLICKHOUSE_PASSWORD"),
    ("langfuse_redis_password", "LANGFUSE_REDIS_PASSWORD"),
    ("langfuse_nextauth_secret", "LANGFUSE_NEXTAUTH_SECRET"),
    ("langfuse_salt", "LANGFUSE_SALT"),
    ("langfuse_encryption_key", "LANGFUSE_ENCRYPTION_KEY"),
    ("langfuse_admin_password", "LANGFUSE_ADMIN_PASSWORD"),
    ("langfuse_public_key", "LANGFUSE_PUBLIC_KEY"),
    ("langfuse_secret_key", "LANGFUSE_SECRET_KEY"),
]


@pytest.mark.parametrize(("field", "env_name"), _LANGFUSE_SECRET_FIELDS)
def test_langfuse_raises_on_any_empty_secret(
    full_config: NexusConfig, full_env: BootstrapEnv, field: str, env_name: str
) -> None:
    """Every one of the nine must stop the deploy, named in the message.

    Parametrised over all of them because a guard over a hand-picked subset
    passes a single-field test while the rest can still render empty -- and
    each empty value fails somewhere far from here: a store's first-start
    init, the web env schema, or an initialiser that silently creates no
    admin on a stack with sign-up disabled.
    """
    from nexus_deploy.service_env import _render_langfuse

    config = full_config.model_copy(update={field: ""})
    with pytest.raises(ServiceEnvError, match=env_name):
        _render_langfuse(config, full_env)


@pytest.mark.parametrize(
    "bad_key",
    [
        "0123456789abcdef" * 3,  # 48 chars: right alphabet, wrong length
        "0123456789abcdef" * 4 + "0",  # 65 chars
        "g" * 64,  # right length, not hex
        "0123456789ABCDEF" * 4,  # upper case: not what random_id.hex emits
    ],
)
def test_langfuse_rejects_a_malformed_encryption_key(
    full_config: NexusConfig, full_env: BootstrapEnv, bad_key: str
) -> None:
    """Langfuse validates ENCRYPTION_KEY at startup (exactly 64 characters,
    documented as 256-bit hex). A value of any other shape did not come from
    `random_id.langfuse_encryption_key.hex`, so fail here with that pointer
    rather than let the web container exit on its own schema."""
    from nexus_deploy.service_env import _render_langfuse

    config = full_config.model_copy(update={"langfuse_encryption_key": bad_key})
    with pytest.raises(ServiceEnvError, match="LANGFUSE_ENCRYPTION_KEY"):
        _render_langfuse(config, full_env)


def test_langfuse_encryption_key_error_does_not_echo_the_value(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The message lands in a public workflow log; a near-miss key is still
    most of a real key."""
    from nexus_deploy.service_env import _render_langfuse

    bad_key = "abcdef0123456789" * 3
    config = full_config.model_copy(update={"langfuse_encryption_key": bad_key})
    with pytest.raises(ServiceEnvError) as excinfo:
        _render_langfuse(config, full_env)
    assert bad_key[:16] not in str(excinfo.value)


def test_langfuse_raises_on_empty_admin_email(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The admin email is LANGFUSE_INIT_USER_EMAIL. Without it the initialiser
    creates no user, and with AUTH_DISABLE_SIGNUP=true nobody can make one."""
    from nexus_deploy.service_env import _render_langfuse

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "admin_email": "",
        }
    )
    with pytest.raises(ServiceEnvError, match="admin email"):
        _render_langfuse(full_config, env)


@pytest.mark.parametrize(
    "field",
    ["r2_data_endpoint", "r2_data_access_key", "r2_data_secret_key", "r2_data_bucket"],
)
def test_langfuse_raises_on_incomplete_r2(
    full_config: NexusConfig, full_env: BootstrapEnv, field: str
) -> None:
    """LANGFUSE_S3_EVENT_UPLOAD_BUCKET is mandatory upstream and ingestion
    writes each event batch to blob storage before the worker processes it,
    so an empty R2 value gives a UI that loads and traces that never arrive."""
    from nexus_deploy.service_env import _render_langfuse

    config = full_config.model_copy(update={field: ""})
    with pytest.raises(ServiceEnvError, match="R2"):
        _render_langfuse(config, full_env)


def test_langfuse_renders_the_full_key_set(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Pinned exactly, so a new value cannot arrive without a guard beside it
    and a compose reference cannot silently lose its source."""
    from nexus_deploy.service_env import _render_langfuse

    rendered = _render_langfuse(full_config, full_env)
    assert rendered.env_vars == {
        "LANGFUSE_DB_PASSWORD": "langfuse-db-pw",
        "LANGFUSE_CLICKHOUSE_PASSWORD": "langfuse-ch-pw",
        "LANGFUSE_REDIS_PASSWORD": "langfuse-redis-pw",
        "LANGFUSE_NEXTAUTH_SECRET": "langfuse-nextauth-secret",
        "LANGFUSE_SALT": "langfuse-salt",
        "LANGFUSE_ENCRYPTION_KEY": "0123456789abcdef" * 4,
        "LANGFUSE_ADMIN_PASSWORD": "langfuse-admin-pw",
        "LANGFUSE_PUBLIC_KEY": "pk-lf-00000000-0000-0000-0000-000000000001",
        "LANGFUSE_SECRET_KEY": "sk-lf-00000000-0000-0000-0000-000000000002",
        "LANGFUSE_ADMIN_EMAIL": "admin@example.com",
        "LANGFUSE_ADMIN_NAME": "admin",
        "LANGFUSE_URL": "https://langfuse.example.com",
        "R2_ENDPOINT": "https://r2.cloudflare.com/account",
        "R2_ACCESS_KEY": "r2-access",
        "R2_SECRET_KEY": "r2-secret",
        "R2_BUCKET": "r2-bucket",
    }


def test_langfuse_url_respects_subdomain_separator(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """NEXTAUTH_URL must be the hostname the tunnel actually serves, or login
    callbacks and links point somewhere else on multi-tenant forks."""
    from nexus_deploy.service_env import _render_langfuse

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "subdomain_separator": "-",
        }
    )
    rendered = _render_langfuse(full_config, env)
    assert rendered.env_vars["LANGFUSE_URL"] == "https://langfuse-example.com"


def test_langfuse_env_file_is_owner_only(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """0o600: an admin password, a project secret key and R2 credentials in
    cleartext -- the default 0o644 would leave them readable by every account
    on the server."""
    from nexus_deploy.service_env import _render_langfuse

    assert _render_langfuse(full_config, full_env).mode == 0o600


# ---------------------------------------------------------------------------
# Keycloak — database and bootstrap secrets, and the issuer hostname
# ---------------------------------------------------------------------------


def test_keycloak_renders_exactly_its_three_keys(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Pinned so a new value cannot arrive without a guard beside it."""
    from nexus_deploy.service_env import _render_keycloak

    rendered = _render_keycloak(full_config, full_env)
    assert rendered.env_vars == {
        "KEYCLOAK_DB_PASSWORD": "keycloak-db-pw",
        "KEYCLOAK_BOOTSTRAP_PASSWORD": "keycloak-bootstrap-pw",
        "KEYCLOAK_DOMAIN": "keycloak.example.com",
    }


def test_keycloak_env_file_never_holds_the_admin_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The password Infisical lists must not reach the container.

    Keycloak keeps ``KC_BOOTSTRAP_ADMIN_*`` in the container environment for
    its whole lifetime, which is why the bootstrap account is a throwaway the
    services hook deletes. Rendering the permanent admin's password into this
    file -- which Compose interpolates into that environment -- would undo it.
    Checked by value as well as by name, so a renamed key cannot slip it in.
    """
    from nexus_deploy.service_env import _render_keycloak

    rendered = _render_keycloak(full_config, full_env)
    assert not any("ADMIN" in key for key in rendered.env_vars)
    assert full_config.keycloak_admin_password not in rendered.env_vars.values()


def test_keycloak_domain_respects_subdomain_separator(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The domain becomes KC_HOSTNAME and so the `iss` of every token; it must
    be whichever hostname the tunnel actually serves."""
    from nexus_deploy.service_env import _render_keycloak

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "subdomain_separator": "-",
        }
    )
    assert _render_keycloak(full_config, env).env_vars["KEYCLOAK_DOMAIN"] == (
        "keycloak-example.com"
    )


@pytest.mark.parametrize(
    ("field", "var"),
    [
        ("keycloak_db_password", "KEYCLOAK_DB_PASSWORD"),
        ("keycloak_admin_password", "KEYCLOAK_ADMIN_PASSWORD"),
        ("keycloak_bootstrap_password", "KEYCLOAK_BOOTSTRAP_PASSWORD"),
    ],
)
def test_keycloak_raises_on_empty_secret(
    full_config: NexusConfig, full_env: BootstrapEnv, field: str, var: str
) -> None:
    """Each secret on its own must stop the deploy, and the message must name
    which one -- a guard that only checked the DB password would pass a
    single-case test while an empty bootstrap password went through.

    The admin password is required although it is not rendered: without it
    the hook cannot create the permanent admin, and a fresh realm would be left
    with only the bootstrap account."""
    from nexus_deploy.service_env import _render_keycloak

    config = full_config.model_copy(update={field: ""})
    with pytest.raises(ServiceEnvError, match=var):
        _render_keycloak(config, full_env)


def test_keycloak_raises_on_empty_domain(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """`service_host` returns the bare prefix for an empty domain, which is
    non-empty, so the compose file's `${KEYCLOAK_DOMAIN:?}` would not catch it
    and Keycloak would start with `https://keycloak` as its issuer."""
    from nexus_deploy.service_env import _render_keycloak

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "domain": "",
        }
    )
    with pytest.raises(ServiceEnvError, match="DOMAIN"):
        _render_keycloak(full_config, env)


def test_keycloak_env_file_is_owner_only(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """0o600: the file holds the database and bootstrap passwords in cleartext."""
    from nexus_deploy.service_env import _render_keycloak

    assert _render_keycloak(full_config, full_env).mode == 0o600


# ---------------------------------------------------------------------------
# QuestDB — fail-fast guard on the PostgreSQL-wire password
# ---------------------------------------------------------------------------


def test_questdb_raises_on_empty_pg_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """An empty value would have QuestDB accept the empty string as its
    PostgreSQL-wire password — worse than the `quest` default it replaces,
    because nothing about it looks wrong in a config dump."""
    from nexus_deploy.service_env import _render_questdb

    config = full_config.model_copy(update={"questdb_pg_password": ""})
    with pytest.raises(ServiceEnvError, match="QUESTDB_PG_PASSWORD"):
        _render_questdb(config, full_env)


def test_questdb_renders_only_the_pg_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The username is set in the compose file, not rendered here, so the
    key set stays at one. Pinned so a second secret cannot arrive without
    a fail-fast guard beside it."""
    from nexus_deploy.service_env import _render_questdb

    rendered = _render_questdb(full_config, full_env)
    assert rendered.env_vars == {"QUESTDB_PG_PASSWORD": "questdb-pg-pw"}


# ---------------------------------------------------------------------------
# OpenSearch — fail-fast guard + one secret used by two containers
# ---------------------------------------------------------------------------


def test_opensearch_raises_on_empty_admin_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """OpenSearch refuses to start without OPENSEARCH_INITIAL_ADMIN_PASSWORD,
    and Dashboards waits on it via service_healthy — so an empty value
    deadlocks the stack on a container that never becomes healthy."""
    from nexus_deploy.service_env import _render_opensearch

    config = full_config.model_copy(update={"opensearch_admin_password": ""})
    with pytest.raises(ServiceEnvError, match="OPENSEARCH_ADMIN_PASSWORD"):
        _render_opensearch(config, full_env)


def test_opensearch_renders_exactly_one_secret(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """One password, used by both containers: the node takes it as its
    initial admin password, Dashboards uses it to authenticate against the
    node. Pinning the key set guards against Marquez's separate OpenSearch
    credential being wired in here by mistake — the two stacks deliberately
    do not share one."""
    from nexus_deploy.service_env import _render_opensearch

    rendered = _render_opensearch(full_config, full_env)
    assert rendered.env_vars == {"OPENSEARCH_ADMIN_PASSWORD": "opensearch-admin-pw"}


# ---------------------------------------------------------------------------
# Marquez — fail-fast guard + the deliberate absence of a domain var
# ---------------------------------------------------------------------------


def test_marquez_raises_on_empty_db_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Empty DB password leaves the dedicated Postgres with no auth,
    and the API then restart-loops behind a cryptic Flyway failure.
    Abort at deploy time pointing at the missing Tofu apply."""
    from nexus_deploy.service_env import _render_marquez

    config = full_config.model_copy(update={"marquez_db_password": ""})
    with pytest.raises(ServiceEnvError, match="MARQUEZ_DB_PASSWORD"):
        _render_marquez(config, full_env)


def test_marquez_raises_on_empty_opensearch_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """OpenSearch refuses to start without OPENSEARCH_INITIAL_ADMIN_PASSWORD,
    and Marquez depends on it via service_healthy — so an empty value
    deadlocks the stack on a container that never becomes healthy, with
    the cause three logs away. Fail at deploy time instead."""
    from nexus_deploy.service_env import _render_marquez

    config = full_config.model_copy(update={"marquez_opensearch_password": ""})
    with pytest.raises(ServiceEnvError, match="MARQUEZ_OPENSEARCH_PASSWORD"):
        _render_marquez(config, full_env)


def test_marquez_renders_exactly_two_secrets(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Marquez has no user management and generates no absolute URLs
    that clients follow, so unlike Lakekeeper it needs no *_DOMAIN
    variable. Pinning the exact key set guards against one being added
    back on autopilot when copying a neighbouring renderer, and against
    a third secret arriving without a fail-fast guard beside it."""
    from nexus_deploy.service_env import _render_marquez

    rendered = _render_marquez(full_config, full_env)
    assert rendered.env_vars == {
        "MARQUEZ_DB_PASSWORD": "marquez-db-pw",
        "MARQUEZ_OPENSEARCH_PASSWORD": "marquez-os-pw",
    }


def test_lakekeeper_renders_domain_from_bootstrap_env(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """LAKEKEEPER_DOMAIN must be derived from BootstrapEnv (subdomain
    'lakekeeper' + DOMAIN via service_host). Lakekeeper bakes the
    domain into LAKEKEEPER__BASE_URI which it then embeds in REST
    catalog responses — wrong value breaks every PyIceberg / Spark
    client that follows the returned URIs."""
    from nexus_deploy.service_env import _render_lakekeeper

    rendered = _render_lakekeeper(full_config, full_env)
    assert rendered.env_vars["LAKEKEEPER_DOMAIN"] == "lakekeeper.example.com"
    assert rendered.env_vars["LAKEKEEPER_DB_PASSWORD"] == "lakekeeper-db-pw"


def test_lakekeeper_domain_respects_subdomain_separator(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Multi-tenant forks set subdomain_separator='-' for flat
    subdomains (lakekeeper-user1.example.com). Renderer must use
    service_host so it picks up that override — without it,
    LAKEKEEPER__BASE_URI would point at the wrong host and every
    Iceberg-aware client following catalog responses would hit a
    non-existent endpoint."""
    from nexus_deploy.service_env import _render_lakekeeper

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "subdomain_separator": "-",
        }
    )
    rendered = _render_lakekeeper(full_config, env)
    assert rendered.env_vars["LAKEKEEPER_DOMAIN"] == "lakekeeper-example.com"


# ---------------------------------------------------------------------------
# Evidence — pipes through evidence_db_password + domain composition
# ---------------------------------------------------------------------------


def test_evidence_renders_db_password_and_domain(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Evidence's bundled sample project queries evidence-db, the
    Postgres container the stack owns, so the renderer pipes through the
    dedicated evidence_db_password plus the absolute public URL Evidence
    bakes into OG tags + canonical links.
    """
    from nexus_deploy.service_env import _render_evidence

    rendered = _render_evidence(full_config, full_env)
    assert rendered.env_vars["EVIDENCE_DB_PASSWORD"] == full_config.evidence_db_password
    assert rendered.env_vars["EVIDENCE_BASE_URL"] == "https://evidence.example.com"


def test_evidence_does_not_reach_for_the_shared_postgres_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The regression this stack shipped with: the bundled source pointed
    at the shared `postgres` stack, which is not core and therefore off
    unless the operator enables it. Evidence runs `npm run sources` before
    the dev server and treats an unreachable source as fatal, so enabling
    Evidence alone crash-looped on `getaddrinfo EAI_AGAIN postgres`.

    Emitting POSTGRES_PASSWORD is the tell that the shared instance is
    back in the picture -- the compose reads exactly this name into
    EVIDENCE_SOURCE__<source>__password.
    """
    from nexus_deploy.service_env import _render_evidence

    rendered = _render_evidence(full_config, full_env)
    assert "POSTGRES_PASSWORD" not in rendered.env_vars


def test_evidence_domain_respects_subdomain_separator(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Multi-tenant forks set subdomain_separator='-' for flat
    subdomains (evidence-user1.example.com). Renderer must use
    service_host so EVIDENCE_BASE_URL tracks that override."""
    from nexus_deploy.service_env import _render_evidence

    env = BootstrapEnv(
        **{
            **{k: getattr(full_env, k) for k in full_env.__dataclass_fields__},
            "domain": "user1.example.com",
            "subdomain_separator": "-",
        }
    )
    rendered = _render_evidence(full_config, env)
    assert rendered.env_vars["EVIDENCE_BASE_URL"] == "https://evidence-user1.example.com"


def test_evidence_does_not_raise_on_empty_db_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Evidence has no fail-fast guard. The renderer stays silent so the
    failure surfaces where it is legible -- an auth error in the
    evidence container's own log -- rather than as a pipeline abort that
    names no service. Raising here would trade one for the other."""
    from nexus_deploy.service_env import _render_evidence

    config = full_config.model_copy(update={"evidence_db_password": ""})
    rendered = _render_evidence(config, full_env)
    assert rendered.env_vars["EVIDENCE_DB_PASSWORD"] == ""


# ---------------------------------------------------------------------------
# SFTPGo — fail-fast guard
# ---------------------------------------------------------------------------


def test_sftpgo_raises_on_empty_admin_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """R-guard: empty admin password aborts the deploy with a
    fail-fast ServiceEnvError rather than silently writing an
    insecure config."""
    config = full_config.model_copy(update={"sftpgo_admin_password": ""})
    with pytest.raises(ServiceEnvError, match="SFTPGO_ADMIN_PASSWORD"):
        _render_sftpgo(config, full_env)


def test_sftpgo_raises_on_empty_user_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    config = full_config.model_copy(update={"sftpgo_user_password": ""})
    with pytest.raises(ServiceEnvError, match="SFTPGO_USER_PASSWORD"):
        _render_sftpgo(config, full_env)


def test_sftpgo_renders_with_mode_0o600(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """R-security: SFTPGo .env mode is 0o600 (admin credential in cleartext)."""
    rendered = _render_sftpgo(full_config, full_env)
    assert rendered.mode == 0o600
    assert rendered.env_vars == {"SFTPGO_ADMIN_PASSWORD": "sftpgo-admin"}


# ---------------------------------------------------------------------------
# pg-ducklake — conditional S3 bootstrap SQL with SQL escape
# ---------------------------------------------------------------------------


def test_pg_ducklake_local_only_when_no_s3(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """No Hetzner S3 → fallback SQL only sets local table path."""
    config = full_config.model_copy(update={"hetzner_s3_server": ""})
    rendered = _render_pg_ducklake(config, full_env)
    assert len(rendered.sidecars) == 1
    sql = rendered.sidecars[0].content
    assert "ducklake.default_table_path = '/var/lib/ducklake/'" in sql
    assert "create_simple_secret" not in sql
    assert "drop_secret" not in sql


def test_pg_ducklake_with_s3_creates_secret(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    rendered = _render_pg_ducklake(full_config, full_env)
    sql = rendered.sidecars[0].content
    assert "duckdb.create_simple_secret(" in sql
    assert "duckdb.drop_secret('ducklake_s3')" in sql
    assert "key_id := 'hetzner-access'" in sql
    assert "endpoint := 'fsn1.your-objectstorage.com'" in sql
    assert "scope := 's3://ducklake-bucket/'" in sql
    assert "ducklake.default_table_path = 's3://ducklake-bucket/'" in sql
    assert "pg_reload_conf()" in sql


def test_pg_ducklake_sql_escapes_single_quotes_in_secret(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """R-injection: a secret containing single quotes must be SQL-escaped."""
    config = full_config.model_copy(update={"hetzner_s3_secret_key": "evil'; DROP TABLE--"})
    rendered = _render_pg_ducklake(config, full_env)
    sql = rendered.sidecars[0].content
    # Single quotes doubled, no unescaped '
    assert "secret := 'evil''; DROP TABLE--'" in sql
    # The dangerous unquoted form must NOT appear
    assert "'; DROP TABLE--';" not in sql.replace("''", "")


def test_pg_ducklake_sidecar_path_is_init_subdir(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    rendered = _render_pg_ducklake(full_config, full_env)
    assert rendered.sidecars[0].relative_path == "init/00-ducklake-bootstrap.sql"


# ---------------------------------------------------------------------------
# SeaweedFS — sidecar s3.json
# ---------------------------------------------------------------------------


def test_seaweedfs_renders_s3_json_sidecar(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    rendered = _render_seaweedfs(full_config, full_env)
    assert len(rendered.sidecars) == 1
    sidecar = rendered.sidecars[0]
    assert sidecar.relative_path == "s3.json"
    # Parse it back and check shape
    import json as _json

    parsed = _json.loads(sidecar.content)
    assert parsed["identities"][0]["name"] == "admin"
    assert parsed["identities"][0]["credentials"][0]["accessKey"] == "nexus-seaweedfs"
    assert parsed["identities"][0]["credentials"][0]["secretKey"] == "seaweed-pw"
    assert "Admin" in parsed["identities"][0]["actions"]


# ---------------------------------------------------------------------------
# LakeFS — 2-path conditional (S3 vs local)
# ---------------------------------------------------------------------------


def test_lakefs_local_when_no_s3(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """When Hetzner S3 vars are missing, LakeFS falls back to local
    blockstore."""
    config = full_config.model_copy(update={"hetzner_s3_server": ""})
    rendered = _render_lakefs(config, full_env)
    assert rendered.env_vars["LAKEFS_BLOCKSTORE_TYPE"] == "local"
    assert "LAKEFS_BLOCKSTORE_LOCAL_PATH" in rendered.env_vars
    assert "LAKEFS_BLOCKSTORE_S3_ENDPOINT" not in rendered.env_vars


def test_lakefs_s3_path_emits_all_s3_fields(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    rendered = _render_lakefs(full_config, full_env)
    assert rendered.env_vars["LAKEFS_BLOCKSTORE_TYPE"] == "s3"
    assert (
        rendered.env_vars["LAKEFS_BLOCKSTORE_S3_ENDPOINT"] == "https://fsn1.your-objectstorage.com"
    )
    assert rendered.env_vars["LAKEFS_BLOCKSTORE_S3_REGION"] == "fsn1"
    assert "LAKEFS_BLOCKSTORE_LOCAL_PATH" not in rendered.env_vars


def test_lakefs_postgres_connection_string_includes_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    rendered = _render_lakefs(full_config, full_env)
    assert "lakefs-db" in rendered.env_vars["LAKEFS_DATABASE_POSTGRES_CONNECTION_STRING"]


# ---------------------------------------------------------------------------
# Filestash — bcrypt + jq + base64
# ---------------------------------------------------------------------------


def test_bcrypt_password_produces_a_hash_that_verifies() -> None:
    """The property that matters, rather than the shape of the string."""
    import bcrypt

    result = _bcrypt_password("test-pw")

    assert bcrypt.checkpw(b"test-pw", result.encode())
    assert not bcrypt.checkpw(b"test-pw ", result.encode())


def test_bcrypt_password_keeps_the_2y_marker() -> None:
    """Load-bearing, and measured: with the digest held constant and only
    the marker changed, `htpasswd -vb` accepts `$2y$` and `$2a$` and
    REJECTS `$2b$`, which is what the library emits by default. Consumers
    saw `$2y$` from the htpasswd binary this replaced (#898), so they keep
    seeing it."""
    assert _bcrypt_password("test-pw").startswith("$2y$10$")


def test_bcrypt_password_needs_no_external_binary() -> None:
    """The whole point of #898: the job image has no htpasswd, and a render
    that shells out dies there. Run with an empty PATH — nothing can be
    found, so a subprocess call cannot silently still be doing the work."""
    import os

    original = os.environ.get("PATH", "")
    try:
        os.environ["PATH"] = ""
        result = _bcrypt_password("test-pw")
    finally:
        os.environ["PATH"] = original

    assert result.startswith("$2y$10$")


def test_bcrypt_password_refuses_more_than_bcrypt_can_hash() -> None:
    """bcrypt takes 72 bytes. The library refuses a longer value; htpasswd
    truncated silently — measured, a 100-character password produced a hash
    and exit 0 — so such a value used to authenticate on its first 72 bytes.
    Refusing is better, but the message has to name the field rather than
    the algorithm."""
    with pytest.raises(ServiceEnvError, match="filestash_admin_password"):
        _bcrypt_password("x" * 73)

    # The boundary itself still works, and in bytes rather than characters.
    assert _bcrypt_password("x" * 72).startswith("$2y$")
    with pytest.raises(ServiceEnvError):
        _bcrypt_password("ä" * 37)  # 74 bytes as UTF-8, 37 characters


def test_bcrypt_password_salts_each_call() -> None:
    """A fixed salt would make two stacks with the same password share a
    hash, and make the hash a lookup key across deployments."""
    assert _bcrypt_password("same") != _bcrypt_password("same")


def test_filestash_escapes_dollar_signs_for_compose(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """R-quirk: bcrypt hashes contain ``$`` which needs ``$$`` for
    docker-compose env parsing."""
    with patch("nexus_deploy.service_env._bcrypt_password", return_value="$2y$10$hash"):
        rendered = _render_filestash(full_config, full_env)
    assert rendered.env_vars["ADMIN_PASSWORD"] == "$$2y$$10$$hash"


def test_filestash_no_admin_password_means_empty_admin_field(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    config = full_config.model_copy(update={"filestash_admin_password": ""})
    rendered = _render_filestash(config, full_env)
    assert rendered.env_vars["ADMIN_PASSWORD"] == ""


def test_filestash_emits_config_json_when_s3_configured(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """At least one S3 backend (R2 in this fixture) → CONFIG_JSON
    base64-encoded."""
    with patch("nexus_deploy.service_env._bcrypt_password", return_value="$2y$10$hash"):
        rendered = _render_filestash(full_config, full_env)
    assert "CONFIG_JSON" in rendered.env_vars
    # Base64-decode and parse
    import base64
    import json as _json

    decoded = base64.b64decode(rendered.env_vars["CONFIG_JSON"]).decode()
    parsed = _json.loads(decoded)
    assert "connections" in parsed
    # We have R2 + Hetzner configured in fixture, External is empty
    labels = [c["label"] for c in parsed["connections"]]
    assert "R2 Datalake" in labels
    assert "Hetzner Storage" in labels
    # Middleware shape (legacy parity): identity_provider + attribute_mapping
    assert "middleware" in parsed
    assert parsed["middleware"]["identity_provider"]["type"] == "passthrough"
    assert parsed["middleware"]["attribute_mapping"]["related_backend"] == "R2 Datalake"
    # params is JSON-stringified per legacy (Filestash encrypts each)
    decoded_params = _json.loads(parsed["middleware"]["attribute_mapping"]["params"])
    # Bucket paths must be /<bucket>/ (leading + trailing slash)
    assert decoded_params["R2 Datalake"]["path"] == "/r2-bucket/"
    assert decoded_params["Hetzner Storage"]["path"] == "/general-bucket/"


def test_filestash_no_config_json_when_no_s3(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """No S3 backends → no CONFIG_JSON line."""
    no_s3 = full_config.model_copy(
        update={
            "r2_data_endpoint": "",
            "r2_data_access_key": "",
            "hetzner_s3_server": "",
            "hetzner_s3_access_key": "",
            "external_s3_endpoint": "",
            "external_s3_access_key": "",
        },
    )
    with patch("nexus_deploy.service_env._bcrypt_password", return_value="$2y$10$hash"):
        rendered = _render_filestash(no_s3, full_env)
    assert "CONFIG_JSON" not in rendered.env_vars


# ---------------------------------------------------------------------------
# Forgejo workspace block — append + idempotency
# ---------------------------------------------------------------------------


def test_strip_forgejo_block_on_clean_content_is_noop() -> None:
    content = "FOO=bar\nBAZ=qux\n"
    assert _strip_forgejo_block(content) == content


def test_strip_forgejo_block_of_an_all_block_file_is_empty() -> None:
    """A file that held nothing but the block must strip to nothing.

    The helper used to append a newline unconditionally, so this case
    came back as a lone "\n" and the caller wrote the fresh block onto a
    blank first line. It stabilised there rather than accumulating, so
    the symptom was cosmetic — but the .env is generated output and a
    stray leading blank line is noise nobody chose.
    """
    content = (
        "\n"
        "# >>> Forgejo workspace repo (auto-generated, do not edit)\n"
        "FORGEJO_URL=http://forgejo:3000\n"
        "# <<< Forgejo workspace repo\n"
    )
    assert _strip_forgejo_block(content) == ""


def test_strip_forgejo_block_removes_existing_block() -> None:
    content = (
        "FOO=bar\n"
        "# >>> Forgejo workspace repo (auto-generated, do not edit)\n"
        "FORGEJO_URL=http://forgejo:3000\n"
        "OLD=stale\n"
        "# <<< Forgejo workspace repo\n"
        "BAZ=qux\n"
    )
    cleaned = _strip_forgejo_block(content)
    assert "OLD=stale" not in cleaned
    assert ">>> Forgejo workspace" not in cleaned
    assert "FOO=bar" in cleaned
    assert "BAZ=qux" in cleaned


def test_append_forgejo_workspace_block_idempotent(tmp_path: Path) -> None:
    """R-idempotency: re-running adds the block once, doesn't pile."""
    stacks = tmp_path / "stacks"
    (stacks / "jupyter").mkdir(parents=True)
    (stacks / "jupyter" / ".env").write_text("EXISTING=value\n")

    cfg = ForgejoWorkspaceConfig(
        forgejo_repo_url="http://forgejo:3000/admin/repo",
        forgejo_username="admin",
        forgejo_password="pw",
        git_author_name="admin",
        git_author_email="admin@example.com",
        repo_name="repo",
    )
    # First append
    appended1 = append_forgejo_workspace_block(cfg, ["jupyter", "gitea"], stacks_dir=stacks)
    content1 = (stacks / "jupyter" / ".env").read_text()
    assert appended1 == ("jupyter",)
    assert content1.count("# >>> Forgejo workspace") == 1

    # Second append with different password — should still have ONE block.
    cfg2 = ForgejoWorkspaceConfig(
        forgejo_repo_url="http://forgejo:3000/admin/repo",
        forgejo_username="admin",
        forgejo_password="new-pw",
        git_author_name="admin",
        git_author_email="admin@example.com",
        repo_name="repo",
    )
    append_forgejo_workspace_block(cfg2, ["jupyter", "gitea"], stacks_dir=stacks)
    content2 = (stacks / "jupyter" / ".env").read_text()
    assert content2.count("# >>> Forgejo workspace") == 1
    assert "FORGEJO_PASSWORD=new-pw" in content2
    assert "FORGEJO_PASSWORD=pw\n" not in content2  # old password gone
    # Original content preserved
    assert "EXISTING=value" in content2


def test_append_forgejo_workspace_block_lists_course_repos(tmp_path: Path) -> None:
    """COURSE_REPO_URLS is comma-joined for the git consumers' entrypoints,
    and present but empty when the stack has no course repositories."""
    stacks = tmp_path / "stacks"
    (stacks / "jupyter").mkdir(parents=True)
    (stacks / "jupyter" / ".env").write_text("")

    base = ForgejoWorkspaceConfig(
        forgejo_repo_url="http://forgejo:3000/u/repo_u.git",
        forgejo_username="u",
        forgejo_password="pw",
        git_author_name="u",
        git_author_email="u@example.com",
        repo_name="repo_u",
    )
    cfg = dataclasses.replace(
        base,
        course_repo_urls=(
            "http://forgejo:3000/nexus/course-a.git",
            "http://forgejo:3000/nexus/course-b.git",
        ),
    )
    append_forgejo_workspace_block(cfg, ["jupyter"], stacks_dir=stacks)
    content = (stacks / "jupyter" / ".env").read_text()
    assert (
        "COURSE_REPO_URLS=http://forgejo:3000/nexus/course-a.git,"
        "http://forgejo:3000/nexus/course-b.git\n"
    ) in content

    append_forgejo_workspace_block(base, ["jupyter"], stacks_dir=stacks)
    assert "COURSE_REPO_URLS=\n" in (stacks / "jupyter" / ".env").read_text()


def test_append_forgejo_skips_disabled_services(tmp_path: Path) -> None:
    stacks = tmp_path / "stacks"
    (stacks / "jupyter").mkdir(parents=True)
    (stacks / "jupyter" / ".env").write_text("X=1\n")

    cfg = ForgejoWorkspaceConfig(
        forgejo_repo_url="x",
        forgejo_username="x",
        forgejo_password="x",
        git_author_name="x",
        git_author_email="x",
        repo_name="x",
    )
    # marimo not enabled; jupyter is
    appended = append_forgejo_workspace_block(cfg, ["jupyter"], stacks_dir=stacks)
    assert appended == ("jupyter",)


def test_append_forgejo_skips_when_env_missing(tmp_path: Path) -> None:
    """A service in the enabled list but without .env yet (e.g.
    spec failed to render) — append silently skips it."""
    stacks = tmp_path / "stacks"
    (stacks / "jupyter").mkdir(parents=True)
    # NO .env file written
    cfg = ForgejoWorkspaceConfig(
        forgejo_repo_url="x",
        forgejo_username="x",
        forgejo_password="x",
        git_author_name="x",
        git_author_email="x",
        repo_name="x",
    )
    appended = append_forgejo_workspace_block(cfg, ["jupyter"], stacks_dir=stacks)
    assert appended == ()


# ---------------------------------------------------------------------------
# render_all_env_files — orchestration
# ---------------------------------------------------------------------------


def test_render_prefect_emits_r2_credentials(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """R-prefect-r2-explicit (#531 R4 #9): the four R2_* keys MUST
    appear in stacks/prefect/.env. The seeded NYC Green-Taxi flow
    reads them at task entry; an accidentally-dropped key would crash
    the flow with a confusing boto/DuckDB error instead of a clear
    'configure R2 first' hint, so this test pins the contract
    explicitly rather than relying on the catch-all generic-render
    smoke test."""
    config = full_config.model_copy(
        update={
            "r2_data_endpoint": "https://r2.example.com",
            "r2_data_access_key": "ak-prefect",
            "r2_data_secret_key": "sk-prefect",
            "r2_data_bucket": "prefect-bucket",
        },
    )
    render_all_env_files(config, full_env, ["prefect"], stacks_dir=tmp_path)
    prefect_env = (tmp_path / "prefect" / ".env").read_text()
    assert "R2_ENDPOINT=https://r2.example.com" in prefect_env
    assert "R2_ACCESS_KEY=ak-prefect" in prefect_env
    assert "R2_SECRET_KEY=sk-prefect" in prefect_env
    assert "R2_BUCKET=prefect-bucket" in prefect_env


def test_render_prefect_emits_empty_r2_when_unconfigured(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """When the optional R2 datalake isn't configured (r2_data_*
    fields blank), the R2_* keys are still written but with empty
    values. The Prefect flow's upfront precondition check catches
    those and raises a clear error rather than letting boto crash
    at runtime."""
    config = full_config.model_copy(
        update={
            "r2_data_endpoint": "",
            "r2_data_access_key": "",
            "r2_data_secret_key": "",
            "r2_data_bucket": "",
        },
    )
    render_all_env_files(config, full_env, ["prefect"], stacks_dir=tmp_path)
    prefect_env = (tmp_path / "prefect" / ".env").read_text()
    # Keys present, values empty — the seed flow reads via os.environ.get
    # which returns "" (falsy) in the precondition check.
    assert "R2_ENDPOINT=\n" in prefect_env
    assert "R2_ACCESS_KEY=\n" in prefect_env
    assert "R2_SECRET_KEY=\n" in prefect_env
    assert "R2_BUCKET=\n" in prefect_env


def test_render_all_writes_only_enabled_services(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """Disabled services should NOT have a .env file written."""
    enabled = ["postgres", "kestra"]
    result = render_all_env_files(full_config, full_env, enabled, stacks_dir=tmp_path)

    assert (tmp_path / "postgres" / ".env").exists()
    assert (tmp_path / "kestra" / ".env").exists()
    # forgejo is NOT in enabled
    assert not (tmp_path / "gitea" / ".env").exists()

    # Counts
    rendered = {s.service for s in result.services if s.status == "rendered"}
    assert "postgres" in rendered
    assert "kestra" in rendered
    skipped_not_enabled = {s.service for s in result.services if s.status == "skipped-not-enabled"}
    assert "gitea" in skipped_not_enabled


def test_render_all_marimo_creates_env_file_for_forgejo_append(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """R-marimo-forgejo (#531): Marimo MUST get a (possibly empty) ``.env``
    file from its EnvSpec render — without it,
    ``append_forgejo_workspace_block`` sees ``not env_path.exists()``
    and silently skips, leaving Marimo with no FORGEJO_REPO_URL /
    FORGEJO_USERNAME / FORGEJO_PASSWORD / REPO_NAME plumbed through to
    the container, so the workspace repo never becomes visible in
    the Marimo UI. This was the bug observed during initial-setup
    testing.
    """
    result = render_all_env_files(full_config, full_env, ["marimo"], stacks_dir=tmp_path)
    marimo_env = tmp_path / "marimo" / ".env"
    assert marimo_env.exists(), "Marimo spec must produce stacks/marimo/.env"
    marimo_result = next(s for s in result.services if s.service == "marimo")
    assert marimo_result.status == "rendered"


def test_render_all_marimo_then_append_forgejo_block_succeeds(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """End-to-end: render_all_env_files creates Marimo's .env, then
    append_forgejo_workspace_block writes the Forgejo coords into it."""
    render_all_env_files(full_config, full_env, ["marimo"], stacks_dir=tmp_path)
    cfg = ForgejoWorkspaceConfig(
        forgejo_repo_url="http://forgejo:3000/owner/workspace.git",
        forgejo_username="ops",
        forgejo_password="pw",
        git_author_name="Operator",
        git_author_email="ops@example.com",
        repo_name="workspace",
    )
    appended = append_forgejo_workspace_block(cfg, ["marimo"], stacks_dir=tmp_path)
    assert appended == ("marimo",)
    content = (tmp_path / "marimo" / ".env").read_text()
    # Assert ALL env-vars the Forgejo-integrated stacks depend on. The
    # original bug was that ZERO of them landed in .env (file didn't
    # exist for the appender), but a future regression that drops
    # only one (e.g. FORGEJO_PASSWORD or WORKSPACE_BRANCH) would still
    # let the clone fail in production — Prefect's `pull:` step
    # explicitly references WORKSPACE_BRANCH in the seeded manifest,
    # and Marimo's clone step needs the four FORGEJO_* + REPO_NAME.
    # Each line is asserted explicitly.
    assert "FORGEJO_REPO_URL=http://forgejo:3000/owner/workspace.git" in content
    assert "FORGEJO_USERNAME=ops" in content
    assert "FORGEJO_PASSWORD=pw" in content
    assert "REPO_NAME=workspace" in content
    # WORKSPACE_BRANCH defaults to "main" when not explicitly set on
    # the ForgejoWorkspaceConfig — locks the back-compat default in.
    assert "WORKSPACE_BRANCH=main" in content


def test_render_all_code_server_creates_env_file_for_forgejo_append(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """R-code-server-forgejo (#580 follow-up): code-server MUST get a
    (possibly empty) ``.env`` file from its EnvSpec render — same bug
    class as the Marimo fix in commit fb586ab. Without it,
    ``append_forgejo_workspace_block`` sees ``not env_path.exists()``
    and silently skips, leaving code-server with no FORGEJO_REPO_URL /
    FORGEJO_USERNAME / FORGEJO_PASSWORD / REPO_NAME plumbed through; the
    compose entrypoint's clone step then never fires and students see
    only the bare /home/coder/ instead of the workspace fork.
    """
    result = render_all_env_files(full_config, full_env, ["code-server"], stacks_dir=tmp_path)
    code_server_env = tmp_path / "code-server" / ".env"
    assert code_server_env.exists(), "code-server spec must produce stacks/code-server/.env"
    code_server_result = next(s for s in result.services if s.service == "code-server")
    assert code_server_result.status == "rendered"


def test_render_all_code_server_then_append_forgejo_block_succeeds(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """End-to-end for code-server: render_all_env_files creates the
    .env, then append_forgejo_workspace_block writes the Forgejo coords
    into it. Mirrors the equivalent Marimo test (commit fb586ab) —
    these two tests together pin the invariant for every entry in
    _FORGEJO_APPEND_TARGETS: spec render must create the .env so the
    Forgejo-append helper can populate it."""
    render_all_env_files(full_config, full_env, ["code-server"], stacks_dir=tmp_path)
    cfg = ForgejoWorkspaceConfig(
        forgejo_repo_url="http://forgejo:3000/owner/workspace.git",
        forgejo_username="ops",
        forgejo_password="pw",
        git_author_name="Operator",
        git_author_email="ops@example.com",
        repo_name="workspace",
    )
    appended = append_forgejo_workspace_block(cfg, ["code-server"], stacks_dir=tmp_path)
    assert appended == ("code-server",)
    content = (tmp_path / "code-server" / ".env").read_text()
    assert "FORGEJO_REPO_URL=http://forgejo:3000/owner/workspace.git" in content
    assert "FORGEJO_USERNAME=ops" in content
    assert "FORGEJO_PASSWORD=pw" in content
    assert "REPO_NAME=workspace" in content
    assert "WORKSPACE_BRANCH=main" in content


def test_render_all_code_server_never_emits_nexus_postgres_enabled(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """Regression guard for #593 (SQLTools revert): NEXUS_POSTGRES_ENABLED
    must NEVER appear in code-server's .env, regardless of whether
    postgres is in the enabled list. The old wiring (added in #588,
    reverted in #593) used this flag to trigger a settings.json write
    that leaked the Postgres admin password in plaintext into the
    persistent volume. If a future PR re-introduces a postgres-aware
    branch in _render_code_server, this test fails — forcing a
    deliberate review of whether the new mechanism re-creates the
    password-leak class of bug."""
    # With postgres enabled
    render_all_env_files(full_config, full_env, ["code-server", "postgres"], stacks_dir=tmp_path)
    content = (tmp_path / "code-server" / ".env").read_text()
    assert "NEXUS_POSTGRES_ENABLED" not in content
    # With postgres NOT enabled (paranoid: ensure no accidental emit)
    render_all_env_files(full_config, full_env, ["code-server"], stacks_dir=tmp_path)
    content = (tmp_path / "code-server" / ".env").read_text()
    assert "NEXUS_POSTGRES_ENABLED" not in content


def test_render_all_prefect_then_append_forgejo_block_writes_custom_branch(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """R-workspace-branch (#531 R8 #4): a non-default branch (e.g.
    'master' on a mirrored upstream) must propagate to .env so
    Prefect's `pull:` step and any Kestra/Meltano clone step uses
    the right ref. Without explicit coverage, a future regression
    that ignores the cfg.workspace_branch field would silently keep
    'main' and break mirrored Prefect workspaces."""
    render_all_env_files(full_config, full_env, ["prefect"], stacks_dir=tmp_path)
    cfg = ForgejoWorkspaceConfig(
        forgejo_repo_url="http://forgejo:3000/owner/workspace.git",
        forgejo_username="ops",
        forgejo_password="pw",
        git_author_name="Operator",
        git_author_email="ops@example.com",
        repo_name="workspace",
        workspace_branch="master",
    )
    append_forgejo_workspace_block(cfg, ["prefect"], stacks_dir=tmp_path)
    content = (tmp_path / "prefect" / ".env").read_text()
    assert "WORKSPACE_BRANCH=master" in content
    assert "WORKSPACE_BRANCH=main" not in content


def test_render_all_skipped_guard_does_not_write_file(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """A guard-failure (e.g. wikijs without DB password) should
    skip the file write entirely."""
    config = full_config.model_copy(update={"wikijs_db_password": ""})
    result = render_all_env_files(config, full_env, ["wikijs"], stacks_dir=tmp_path)
    assert not (tmp_path / "wikijs" / ".env").exists()
    wikijs_result = next(s for s in result.services if s.service == "wikijs")
    assert wikijs_result.status == "skipped-guard"
    assert "WIKIJS_DB_PASS" in wikijs_result.detail


def test_render_all_propagates_sftpgo_fail_fast(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """SFTPGo with empty password raises ServiceEnvError — that's
    a hard-abort signal for the CLI."""
    config = full_config.model_copy(update={"sftpgo_admin_password": ""})
    with pytest.raises(ServiceEnvError):
        render_all_env_files(config, full_env, ["sftpgo"], stacks_dir=tmp_path)


def test_render_all_jupyter_uses_local_master_when_no_spark(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """R-conditional: jupyter SPARK_MASTER depends on whether spark
    is in the enabled list."""
    render_all_env_files(full_config, full_env, ["jupyter"], stacks_dir=tmp_path)
    content = (tmp_path / "jupyter" / ".env").read_text()
    assert "SPARK_MASTER=local[*]" in content


def test_render_all_jupyter_uses_spark_master_when_spark_enabled(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    render_all_env_files(full_config, full_env, ["jupyter", "spark"], stacks_dir=tmp_path)
    content = (tmp_path / "jupyter" / ".env").read_text()
    assert "SPARK_MASTER=spark://spark-master:7077" in content


def test_render_all_writes_spark_defaults_conf(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """Spark's object-storage config is a file, not environment variables.

    It used to be `SPARK_HADOOP_fs_s3a_*` on all three containers, which
    configured nothing: the official apache/spark image has no
    `SPARK_HADOOP_*` translation (that is a Bitnami feature) and Spark
    itself reads only `AWS_*` from the environment. Measured:

        docker run --rm --entrypoint sh apache/spark:4.2.0 \
          -c 'grep -c SPARK_HADOOP /opt/entrypoint.sh'   ->  0

    The file must exist whenever spark is enabled, credentials or not:
    it is bind-mounted, and Docker creates a *directory* at a mount path
    whose source is missing, after which spark-submit fails on a config
    file that is a directory.
    """
    render_all_env_files(full_config, full_env, ["spark"], stacks_dir=tmp_path)
    # Under conf/, because the compose file mounts the DIRECTORY. A
    # single-file bind mount pins the inode, and the deploy's rsync
    # replaces files rather than rewriting them, so a container outliving
    # a redeploy would keep reading the copy it saw at creation.
    conf = tmp_path / "spark" / "conf" / "spark-defaults.conf"
    assert conf.exists(), "the mount source must exist or Docker makes a directory"

    text = conf.read_text()
    assert "spark.hadoop.fs.s3a.impl" in text
    assert "SPARK_HADOOP" not in text, "that spelling never configured anything"

    # 0o644, not 0o600, and the credentials do not change that: the file is
    # bind-mounted into containers running as uid 185 while the host copy
    # belongs to the deploy user. Same constraint as grafana's prometheus.yml.
    assert conf.stat().st_mode & 0o777 == 0o644


def test_spark_defaults_conf_scopes_credentials_per_bucket(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """Per-bucket keys, because two stores with different endpoints coexist.

    A global `fs.s3a.endpoint` would have to be wrong for one of them.
    """
    config = full_config.model_copy(
        update={
            "r2_data_bucket": "lake-r2",
            "r2_data_endpoint": "https://acct.r2.cloudflarestorage.com",
            "r2_data_access_key": "R2KEY",
            "r2_data_secret_key": "R2SECRET",
            "hetzner_s3_server": "fsn1.your-objectstorage.com",
            "hetzner_s3_bucket_general": "lake-hz",
            "hetzner_s3_access_key": "HZKEY",
            "hetzner_s3_secret_key": "HZSECRET",
        }
    )
    render_all_env_files(config, full_env, ["spark"], stacks_dir=tmp_path)
    text = (tmp_path / "spark" / "conf" / "spark-defaults.conf").read_text()

    for bucket, endpoint, region, key in (
        ("lake-r2", "https://acct.r2.cloudflarestorage.com", "auto", "R2KEY"),
        ("lake-hz", "https://fsn1.your-objectstorage.com", "fsn1", "HZKEY"),
    ):
        prefix = f"spark.hadoop.fs.s3a.bucket.{bucket}"
        assert f"{prefix}.endpoint          {endpoint}" in text
        assert f"{prefix}.access.key        {key}" in text
        # The region is not decorative. Without it R2 answers a bare
        # `400, Request ID: null` — it rejects the request before parsing
        # it. Hetzner tolerates the omission, so a test that only covered
        # one store would have passed while the other was broken, which
        # is what happened on the first deploy of this change.
        assert f"{prefix}.endpoint.region   {region}" in text

    # No global endpoint: with two stores it can only ever be half right.
    assert "\nspark.hadoop.fs.s3a.endpoint" not in text


def test_spark_defaults_conf_omits_a_store_it_cannot_fully_configure(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """All four values or none — a bucket line without credentials is worse
    than no bucket line, because S3A then falls back to the default provider
    chain and fails on an anonymous request instead of saying what is
    missing."""
    config = full_config.model_copy(
        update={
            "r2_data_bucket": "lake-r2",
            "r2_data_endpoint": "https://acct.r2.cloudflarestorage.com",
            "r2_data_access_key": "",
            "r2_data_secret_key": "",
        }
    )
    render_all_env_files(config, full_env, ["spark"], stacks_dir=tmp_path)
    text = (tmp_path / "spark" / "conf" / "spark-defaults.conf").read_text()
    assert "spark.hadoop.fs.s3a.bucket.lake-r2" not in text
    assert "R2: not configured" in text


def test_spark_refuses_a_cleartext_object_storage_endpoint(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """An http:// endpoint would put the access key on the wire in clear.

    Not reachable through the deploy today — `tofu/stack/outputs.tf`
    derives the R2 endpoint with the scheme baked in, and Hetzner's is
    built as an f-string. The check exists because those two are
    asymmetric in a way that is easy to miss: Hetzner's scheme cannot be
    wrong by construction, R2's is taken from config verbatim.

    It raises rather than skipping the store. An `http://` endpoint is a
    misconfiguration, not an absence, and rendering "R2: not configured
    for this deployment" would be a false statement about a store that is
    configured, just wrongly.
    """
    # Credentials in the URL's userinfo, which is one of the two shapes
    # that make echoing an endpoint dangerous (a query string is the other).
    config = full_config.model_copy(
        update={
            "r2_data_bucket": "lake-r2",
            "r2_data_endpoint": "http://URLUSER:URLSECRET@acct.r2.cloudflarestorage.com",
            "r2_data_access_key": "R2KEY",
            "r2_data_secret_key": "R2SECRET",
        }
    )
    with pytest.raises(ServiceEnvError) as excinfo:
        render_all_env_files(config, full_env, ["spark"], stacks_dir=tmp_path)

    message = str(excinfo.value)
    assert "https" in message.lower()

    # Split per value rather than combined: a compound assertion does not
    # say which one leaked. This message aborts the deploy and therefore
    # lands in a GitHub Actions log, which is public for this repository.
    assert "R2KEY" not in message, "the message must not echo the access key"
    assert "R2SECRET" not in message, "the message must not echo the secret key"
    assert "URLUSER" not in message, "the message must not echo URL userinfo"
    assert "URLSECRET" not in message, "the message must not echo a URL password"
    assert "acct.r2.cloudflarestorage.com" not in message, (
        "the message must not echo the endpoint at all — a URL can carry "
        "credentials in shapes this test does not enumerate"
    )


def test_spark_redaction_covers_access_keys(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """Spark's default redaction leaves access keys in plain sight.

    `spark.redaction.regex` defaults to `(?i)secret|password|token`, which
    hides `fs.s3a.secret.key` and shows `fs.s3a.access.key`. The master UI
    on port 8088 renders the environment page for every running
    application, so the default is not enough here.
    """
    render_all_env_files(full_config, full_env, ["spark"], stacks_dir=tmp_path)
    text = (tmp_path / "spark" / "conf" / "spark-defaults.conf").read_text()

    line = next((ln for ln in text.splitlines() if ln.startswith("spark.redaction.regex")), None)
    assert line is not None, "no redaction override; Spark's default shows access keys"
    pattern = line.split(None, 1)[1]
    for token in ("secret", "password", "token", "access"):
        assert token in pattern, f"redaction pattern does not mention {token!r}: {pattern}"


def test_render_all_writes_sidecars_for_seaweedfs(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    render_all_env_files(full_config, full_env, ["seaweedfs"], stacks_dir=tmp_path)
    assert (tmp_path / "seaweedfs" / ".env").exists()
    assert (tmp_path / "seaweedfs" / "s3.json").exists()


def test_render_all_writes_sidecars_for_garage(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    render_all_env_files(full_config, full_env, ["garage"], stacks_dir=tmp_path)
    assert (tmp_path / "garage" / ".env").exists()
    assert (tmp_path / "garage" / "garage.toml").exists()


def test_render_all_pg_ducklake_writes_init_sql(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    render_all_env_files(full_config, full_env, ["pg-ducklake"], stacks_dir=tmp_path)
    assert (tmp_path / "pg-ducklake" / ".env").exists()
    assert (tmp_path / "pg-ducklake" / "init" / "00-ducklake-bootstrap.sql").exists()


def test_render_all_sftpgo_writes_with_mode_600(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """R-security: SFTPGo .env mode is 0o600."""
    render_all_env_files(full_config, full_env, ["sftpgo"], stacks_dir=tmp_path)
    file_mode = stat.S_IMODE((tmp_path / "sftpgo" / ".env").stat().st_mode)
    assert file_mode == 0o600


# ---------------------------------------------------------------------------
# Atomic write — TOCTOU + permission tests (reused setup.py pattern)
# ---------------------------------------------------------------------------


def test_atomic_write_creates_parent_dir(tmp_path: Path) -> None:
    target = tmp_path / "subdir" / ".env"
    _atomic_write(target, "X=1\n")
    assert target.exists()
    assert target.read_text() == "X=1\n"


def test_atomic_write_default_mode_644(tmp_path: Path) -> None:
    target = tmp_path / ".env"
    _atomic_write(target, "X=1\n")
    file_mode = stat.S_IMODE(target.stat().st_mode)
    assert file_mode == 0o644


def test_atomic_write_explicit_mode_600(tmp_path: Path) -> None:
    target = tmp_path / ".env"
    _atomic_write(target, "X=1\n", mode=0o600)
    file_mode = stat.S_IMODE(target.stat().st_mode)
    assert file_mode == 0o600


def test_atomic_write_replaces_existing(tmp_path: Path) -> None:
    target = tmp_path / ".env"
    target.write_text("OLD=1\n")
    _atomic_write(target, "NEW=2\n")
    assert target.read_text() == "NEW=2\n"


# ---------------------------------------------------------------------------
# Snapshot tests — pin per-service rendered content for selected stacks
# ---------------------------------------------------------------------------


def test_snapshot_postgres(
    full_config: NexusConfig, full_env: BootstrapEnv, snapshot: SnapshotAssertion
) -> None:
    from nexus_deploy.service_env import _render_postgres

    rendered = _render_postgres(full_config, full_env)
    assert _render_env_file_content(rendered.env_vars) == snapshot


def test_snapshot_kestra(
    full_config: NexusConfig, full_env: BootstrapEnv, snapshot: SnapshotAssertion
) -> None:
    from nexus_deploy.service_env import _render_kestra

    rendered = _render_kestra(full_config, full_env)
    assert _render_env_file_content(rendered.env_vars) == snapshot


def test_snapshot_hoppscotch_full(
    full_config: NexusConfig, full_env: BootstrapEnv, snapshot: SnapshotAssertion
) -> None:
    """Hoppscotch has 16 vars including derived URLs — snapshot pins
    the entire shape."""
    from nexus_deploy.service_env import _render_hoppscotch

    rendered = _render_hoppscotch(full_config, full_env)
    assert _render_env_file_content(rendered.env_vars) == snapshot


def test_snapshot_lakefs_s3(
    full_config: NexusConfig, full_env: BootstrapEnv, snapshot: SnapshotAssertion
) -> None:
    rendered = _render_lakefs(full_config, full_env)
    assert _render_env_file_content(rendered.env_vars) == snapshot


def test_snapshot_lakefs_local_fallback(
    full_config: NexusConfig, full_env: BootstrapEnv, snapshot: SnapshotAssertion
) -> None:
    config = full_config.model_copy(update={"hetzner_s3_server": ""})
    rendered = _render_lakefs(config, full_env)
    assert _render_env_file_content(rendered.env_vars) == snapshot


def test_snapshot_pg_ducklake_sql_with_s3(
    full_config: NexusConfig, full_env: BootstrapEnv, snapshot: SnapshotAssertion
) -> None:
    rendered = _render_pg_ducklake(full_config, full_env)
    assert rendered.sidecars[0].content == snapshot


def test_snapshot_pg_ducklake_sql_without_s3(
    full_config: NexusConfig, full_env: BootstrapEnv, snapshot: SnapshotAssertion
) -> None:
    config = full_config.model_copy(update={"hetzner_s3_server": ""})
    rendered = _render_pg_ducklake(config, full_env)
    assert rendered.sidecars[0].content == snapshot


def test_snapshot_garage_toml(
    full_config: NexusConfig, full_env: BootstrapEnv, snapshot: SnapshotAssertion
) -> None:
    from nexus_deploy.service_env import _render_garage

    rendered = _render_garage(full_config, full_env)
    assert rendered.sidecars[0].content == snapshot


def test_snapshot_seaweedfs_s3_json(
    full_config: NexusConfig, full_env: BootstrapEnv, snapshot: SnapshotAssertion
) -> None:
    rendered = _render_seaweedfs(full_config, full_env)
    assert rendered.sidecars[0].content == snapshot


def test_snapshot_dify_full(
    full_config: NexusConfig, full_env: BootstrapEnv, snapshot: SnapshotAssertion
) -> None:
    from nexus_deploy.service_env import _render_dify

    rendered = _render_dify(full_config, full_env)
    assert _render_env_file_content(rendered.env_vars) == snapshot


# ---------------------------------------------------------------------------
# CLI integration
# ---------------------------------------------------------------------------


def test_cli_service_env_unknown_arg_returns_2(capsys: pytest.CaptureFixture[str]) -> None:
    from nexus_deploy.__main__ import _service_env

    rc = _service_env(["--bogus"])
    assert rc == 2
    assert "unknown arg" in capsys.readouterr().err


def test_cli_service_env_missing_enabled_returns_2(capsys: pytest.CaptureFixture[str]) -> None:
    from nexus_deploy.__main__ import _service_env

    rc = _service_env([])
    assert rc == 2
    assert "--enabled" in capsys.readouterr().err


def test_cli_service_env_bad_stacks_dir_returns_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from nexus_deploy.__main__ import _service_env

    bogus = tmp_path / "does-not-exist"
    rc = _service_env(["--enabled", "postgres", "--stacks-dir", str(bogus)])
    assert rc == 2
    assert "not a directory" in capsys.readouterr().err


def test_simple_render_functions_smoke(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """Smoke-test every simple render function. Each should produce
    a non-empty env_vars dict for a fully-populated NexusConfig.
    Catches any field-rename drift between NexusConfig and the
    render functions."""
    from nexus_deploy.service_env import (
        _render_appsmith,
        _render_clickhouse,
        _render_cloudbeaver,
        _render_dagster,
        _render_dify,
        _render_dinky,
        _render_flink,
        _render_gitea,
        _render_grafana,
        _render_hoppscotch,
        _render_infisical,
        _render_kestra,
        _render_mage,
        _render_meilisearch,
        _render_meltano,
        _render_nocodb,
        _render_openmetadata,
        _render_pgadmin,
        _render_postgres,
        _render_prefect,
        _render_redpanda_console,
        _render_rustfs,
        _render_s3manager,
        _render_soda,
        _render_spark,
        _render_superset,
        _render_trino,
        _render_wikijs,
        _render_windmill,
        _render_woodpecker,
    )

    simple_renders = (
        _render_infisical,
        _render_grafana,
        _render_dagster,
        _render_kestra,
        _render_cloudbeaver,
        _render_mage,
        _render_meilisearch,
        _render_redpanda_console,
        _render_hoppscotch,
        _render_meltano,
        _render_soda,
        _render_postgres,
        _render_pgadmin,
        _render_prefect,
        _render_windmill,
        _render_superset,
        _render_openmetadata,
        _render_gitea,
        _render_clickhouse,
        _render_trino,
        _render_rustfs,
        _render_woodpecker,
        _render_spark,
        _render_flink,
        _render_dinky,
        _render_s3manager,
        _render_wikijs,
        _render_appsmith,
        _render_nocodb,
        _render_dify,
    )
    for render in simple_renders:
        result = render(full_config, full_env)
        # All simple renders should produce env_vars when fully populated
        # (no skip_reason for happy-path).
        assert result.skip_reason is None or render is _render_dinky
        assert result.env_vars  # non-empty
        # Defensive: no hidden None values leaked
        for v in result.env_vars.values():
            assert isinstance(v, str)


def test_render_pgadmin_emits_pgpass_sidecar(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """pgAdmin's pre-configured 'Nexus PostgreSQL' server references
    PassFile=/pgpass in servers.json; this test pins that the sidecar
    is rendered with libpq's pgpass format (host:port:db:user:pass)
    and the nexus-postgres user (not 'postgres' — see CLAUDE.md
    naming convention). Regression guard: without this sidecar the
    pre-configured connection would prompt for a password on every
    click."""
    from nexus_deploy.service_env import _render_pgadmin

    result = _render_pgadmin(full_config, full_env)
    assert len(result.sidecars) == 1
    pgpass = result.sidecars[0]
    assert pgpass.relative_path == "pgpass"
    assert pgpass.content == "postgres:5432:postgres:nexus-postgres:pg-pw\n"
    # 0o644 so pgAdmin's uid 5050 can read it — libpq's 0o600 check
    # doesn't apply here, see render docstring.
    assert pgpass.mode == 0o644


def test_appsmith_skipped_when_salt_missing(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_appsmith

    config = full_config.model_copy(update={"appsmith_encryption_salt": ""})
    rendered = _render_appsmith(config, full_env)
    assert rendered.skip_reason is not None


def test_nocodb_skipped_when_jwt_missing(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    from nexus_deploy.service_env import _render_nocodb

    config = full_config.model_copy(update={"nocodb_jwt_secret": ""})
    rendered = _render_nocodb(config, full_env)
    assert rendered.skip_reason is not None


def test_dify_skipped_when_admin_pass_missing(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_dify

    config = full_config.model_copy(update={"dify_admin_password": ""})
    rendered = _render_dify(config, full_env)
    assert rendered.skip_reason is not None


def test_woodpecker_skipped_when_agent_secret_missing(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_woodpecker

    config = full_config.model_copy(update={"woodpecker_agent_secret": ""})
    rendered = _render_woodpecker(config, full_env)
    assert rendered.skip_reason is not None


def test_render_all_renders_full_stack_combination(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """Smoke: enable a representative full stack list (one of each
    quirk class) and confirm render-all completes without raise."""
    enabled = [
        "infisical",
        "postgres",
        "kestra",
        "gitea",
        "clickhouse",
        "spark",
        "jupyter",
        "pg-ducklake",
        "lakefs",
        "seaweedfs",
        "garage",
        "filestash",
        "trino",
        "appsmith",
        "dify",
    ]
    with patch("nexus_deploy.service_env._bcrypt_password", return_value="$2y$10$h"):
        result = render_all_env_files(full_config, full_env, enabled, stacks_dir=tmp_path)
    assert result.failed == 0
    assert result.rendered >= 10  # most should render


def test_servicerenderresult_status_is_success_property() -> None:
    from nexus_deploy.service_env import ServiceEnvResult, ServiceRenderResult

    ok = ServiceEnvResult(
        services=(ServiceRenderResult(service="a", status="rendered"),),
    )
    assert ok.is_success is True
    assert ok.failed == 0

    bad = ServiceEnvResult(
        services=(ServiceRenderResult(service="a", status="failed", detail="boom"),),
    )
    assert bad.is_success is False
    assert bad.failed == 1


def test_cli_service_env_happy_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from nexus_deploy.__main__ import _service_env

    secrets = "{}"
    monkeypatch.setattr("sys.stdin.read", lambda: secrets)
    monkeypatch.setenv("DOMAIN", "example.com")
    monkeypatch.setenv("ADMIN_EMAIL", "admin@example.com")
    rc = _service_env(["--enabled", "postgres", "--stacks-dir", str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "rendered=1" in out
    assert (tmp_path / "postgres" / ".env").exists()


# ---------------------------------------------------------------------------
# SUBDOMAIN_SEPARATOR — Issue #540
#
# Multi-tenant forks (e.g. an education / classroom admin panel) provision
# tenants under a shared base domain via flat subdomains. With
# ``subdomain_separator='-'`` and ``DOMAIN='user1.example.com'``,
# the rendered service URLs must compose to ``kestra-user1.example.com``
# etc. so they match the DNS records Tofu provisions.
# ---------------------------------------------------------------------------


def _flat_env() -> BootstrapEnv:
    """A BootstrapEnv configured for a flat-subdomain tenant."""
    return BootstrapEnv(
        domain="user1.example.com",
        admin_email="user1@example.com",
        forgejo_user_email="user1@example.com",
        forgejo_user_username="user1",
        subdomain_separator="-",
    )


def test_separator_dash_kestra_url(full_config: NexusConfig) -> None:
    """KESTRA_URL composes to ``kestra-user1.example.com`` under
    flat-subdomain separator. Without the fix, OAuth callbacks /
    embedded iframe URLs would point at the wrong host."""
    from nexus_deploy.service_env import _render_kestra

    rendered = _render_kestra(full_config, _flat_env())
    assert rendered.env_vars["KESTRA_URL"] == "https://kestra-user1.example.com"


def test_separator_dash_cloudbeaver_url(full_config: NexusConfig) -> None:
    from nexus_deploy.service_env import _render_cloudbeaver

    rendered = _render_cloudbeaver(full_config, _flat_env())
    assert rendered.env_vars["CB_SERVER_URL"] == "https://cloudbeaver-user1.example.com"


def test_separator_dash_hoppscotch_urls(full_config: NexusConfig) -> None:
    """Hoppscotch derives multiple URL fields from a shared `host`;
    all of them must use the same flat-subdomain form."""
    from nexus_deploy.service_env import _render_hoppscotch

    rendered = _render_hoppscotch(full_config, _flat_env())
    expected_host = "hoppscotch-user1.example.com"
    assert rendered.env_vars["VITE_BASE_URL"] == f"https://{expected_host}"
    assert rendered.env_vars["REDIRECT_URL"] == f"https://{expected_host}"
    assert rendered.env_vars["VITE_BACKEND_WS_URL"] == f"wss://{expected_host}/backend/graphql"


def test_separator_dash_prefect_url(full_config: NexusConfig) -> None:
    from nexus_deploy.service_env import _render_prefect

    rendered = _render_prefect(full_config, _flat_env())
    assert rendered.env_vars["PREFECT_UI_API_URL"] == "https://prefect-user1.example.com/api"


def test_separator_dash_nocodb_url(full_config: NexusConfig) -> None:
    from nexus_deploy.service_env import _render_nocodb

    rendered = _render_nocodb(full_config, _flat_env())
    assert rendered.env_vars["NC_PUBLIC_URL"] == "https://nocodb-user1.example.com"


def test_separator_dash_lakefs_s3_domain(full_config: NexusConfig) -> None:
    """LakeFS's S3 gateway domain composes ``s3.<lakefs-host>``.
    With separator='-' the lakefs hostname itself becomes flat;
    the ``s3.`` sub-prefix stays as-is. Result:
    ``s3.lakefs-user1.example.com``."""
    rendered = _render_lakefs(full_config, _flat_env())
    assert rendered.env_vars["LAKEFS_GATEWAYS_S3_DOMAIN_NAME"] == "s3.lakefs-user1.example.com"


# ---------------------------------------------------------------------------
# Forgejo renderer
# ---------------------------------------------------------------------------


def test_forgejo_renders_every_key_the_compose_reads(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The compose file dereferences each of these; a dropped key means
    the stack starts with an empty value rather than failing loudly."""
    from nexus_deploy.service_env import _render_forgejo

    rendered = _render_forgejo(full_config, full_env)

    assert rendered.skip_reason is None
    assert rendered.env_vars == {
        "FORGEJO_DB_PASSWORD": "forgejo-db",
        "FORGEJO_HOST": f"forgejo.{full_env.domain}",
        "DOMAIN": full_env.domain or "",
    }
    # The registration secret belongs to the runner stack. A credential
    # the forge never uses has no business in the environment of the
    # one process here that is exposed through the tunnel.
    assert "FORGEJO_RUNNER_SECRET" not in rendered.env_vars


def test_forgejo_runner_instance_url_is_in_cluster_not_public(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The runner reaches the forge through the CI proxy in its own
    stack. A public URL would route it through the tunnel and
    Cloudflare Access, which it cannot satisfy.

    TLS to a name only this server resolves, and both halves matter
    (#888): the runner hands this URL to every job as GITHUB_API_URL,
    and repo-secret.sh refuses to send a repository-write token to a
    cleartext URL that is not loopback."""
    from nexus_deploy.service_env import _render_forgejo_runner

    rendered = _render_forgejo_runner(full_config, full_env)
    url = rendered.env_vars["FORGEJO_INSTANCE_URL"]
    assert url == "https://forgejo-tls:3443"
    # The two properties the URL is chosen for, stated rather than
    # implied by the literal above: scheme, and a host that is neither
    # public nor the forge's own name on app-network.
    assert url.startswith("https://")
    assert full_env.domain, "the fixture must carry a domain for this to mean anything"
    assert full_env.domain not in url
    assert "//forgejo:" not in url


def test_forgejo_runner_env_carries_only_what_the_runner_needs(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_forgejo_runner

    rendered = _render_forgejo_runner(full_config, full_env)

    assert set(rendered.env_vars) == {"FORGEJO_RUNNER_SECRET", "FORGEJO_INSTANCE_URL"}
    assert "FORGEJO_DB_PASSWORD" not in rendered.env_vars
    # Cleartext registration credential — same reason SFTPGo's env is 0600.
    assert rendered.mode == 0o600


def test_forgejo_skipped_when_db_password_missing(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_forgejo

    config = full_config.model_copy(update={"forgejo_db_password": ""})
    assert _render_forgejo(config, full_env).skip_reason is not None


def test_forgejo_runner_skipped_when_secret_missing(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Guarded as hard as any database password: rendering without it
    starts a runner whose entrypoint fails under `set -e`, handing the
    restart policy an endless loop — a stack that looks alive while its
    CI can never work."""
    from nexus_deploy.service_env import _render_forgejo_runner

    config = full_config.model_copy(update={"forgejo_runner_secret": ""})
    assert _render_forgejo_runner(config, full_env).skip_reason is not None


def test_forgejo_forge_still_renders_without_a_runner_secret(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The forge is core and must come up on servers that never enable
    CI — so it cannot depend on the runner's credential existing."""
    from nexus_deploy.service_env import _render_forgejo

    config = full_config.model_copy(update={"forgejo_runner_secret": ""})
    assert _render_forgejo(config, full_env).skip_reason is None


def test_forgejo_env_file_is_mode_0600(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """This file carries the runner's registration credential and the
    database password in cleartext. 0644 would make both readable to
    every local account on the server — the same reason SFTPGo's env
    is 0600."""
    from nexus_deploy.service_env import _render_forgejo

    assert _render_forgejo(full_config, full_env).mode == 0o600


def test_forgejo_compose_gives_the_runner_secret_only_to_the_runner() -> None:
    """Least privilege across the two stacks.

    Since the split, the registration secret is rendered only into the
    runner stack's `.env` and the forge's does not contain it at all.
    Both stacks still name their values explicitly rather than using
    `env_file:`, which is what keeps a future addition to either file
    from silently reaching every container in it.
    """
    from pathlib import Path

    import yaml

    forge = yaml.safe_load(Path("stacks/forgejo/docker-compose.yml").read_text())
    runner = yaml.safe_load(Path("stacks/forgejo-runner/docker-compose.yml").read_text())

    for compose in (forge, runner):
        assert not [n for n, s in compose["services"].items() if "env_file" in s]

    # The forge stack must not see the registration secret at all.
    for spec in forge["services"].values():
        assert "FORGEJO_RUNNER_SECRET" not in (spec.get("environment") or {})

    holders = [
        name
        for name, spec in runner["services"].items()
        if "FORGEJO_RUNNER_SECRET" in (spec.get("environment") or {})
    ]
    assert holders == ["forgejo-runner"]


def test_forgejo_host_follows_the_subdomain_separator(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """#947: the host Forgejo advertises is the one that is routed.

    A separator of "-" exists only on Nexus-Conductor forks, whose setup
    patch rewrites the DNS records to `forgejo-<user>.<base>`. The dot
    form this used to render (`forgejo.<user>.<base>`) does not resolve
    there — observed on deads8-test — so every clone URL failed. ROOT_URL
    drives clone URLs and OAuth redirects, so it must match the dash form.
    """
    import dataclasses

    from nexus_deploy.service_env import _render_forgejo

    flat = dataclasses.replace(full_env, domain="user1.example.com", subdomain_separator="-")
    assert (
        _render_forgejo(full_config, flat).env_vars["FORGEJO_HOST"] == "forgejo-user1.example.com"
    )

    dotted = dataclasses.replace(full_env, domain="example.com", subdomain_separator=".")
    assert _render_forgejo(full_config, dotted).env_vars["FORGEJO_HOST"] == "forgejo.example.com"


def test_forgejo_compose_uses_the_rendered_host_not_a_hardcoded_dot() -> None:
    """Guard the other half: the renderer can be right while the
    compose file quietly keeps `forgejo.${DOMAIN}`."""
    from pathlib import Path

    lines = Path("stacks/forgejo/docker-compose.yml").read_text().splitlines()
    # Comments only — the header explains *why* it is not the dotted
    # form, so a naive substring check matches the explanation.
    executable = [ln for ln in lines if not ln.lstrip().startswith("#")]

    assert [ln for ln in executable if "${FORGEJO_HOST}" in ln]
    assert not [ln for ln in executable if "forgejo.${DOMAIN}" in ln]


def test_forgejo_runner_is_declared_internal_only_with_no_subdomain() -> None:
    """The schema validator rejects an empty subdomain and port 0, so a
    no-UI service is declared by omission plus the internal_only flag —
    not by placeholder values. Getting this wrong fails the deploy
    before any stack is applied, which no other unit test would catch.
    """
    from pathlib import Path

    import yaml

    entry = yaml.safe_load(Path("services.yaml").read_text())["services"]["forgejo-runner"]

    assert entry["internal_only"] is True
    assert "subdomain" not in entry
    assert entry.get("core", False) is False


def test_influxdb_renders_both_secrets(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """Password and token, and nothing else.

    The username is set in the compose file rather than rendered here, so
    the key set stays at two. Pinned so a third secret cannot arrive
    without a fail-fast guard beside it.
    """
    from nexus_deploy.service_env import _render_influxdb

    rendered = _render_influxdb(full_config, full_env)
    assert rendered.env_vars == {
        "INFLUXDB_ADMIN_PASSWORD": "influxdb-admin-pw",
        "INFLUXDB_ADMIN_TOKEN": "influxdb-admin-token",
    }


def test_influxdb_env_file_is_owner_only(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """0o600: the file holds an admin password and an API token in
    cleartext, so the default 0o644 would leave both readable by every
    account on the server."""
    from nexus_deploy.service_env import _render_influxdb

    assert _render_influxdb(full_config, full_env).mode == 0o600


def test_influxdb_raises_on_empty_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The compose file uses `${VAR:?}`, so an empty value stops the
    container -- but failing here names the cause, while failing there
    produces a compose error the operator has to trace back."""
    from nexus_deploy.service_env import _render_influxdb

    config = full_config.model_copy(update={"influxdb_admin_password": ""})
    with pytest.raises(ServiceEnvError, match="INFLUXDB_ADMIN_PASSWORD"):
        _render_influxdb(config, full_env)


def test_influxdb_raises_on_empty_token(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """Worse than a weak token: DOCKER_INFLUXDB_INIT setup mode accepts an
    empty one, and the resulting instance then has an admin token that is
    the empty string."""
    from nexus_deploy.service_env import _render_influxdb

    config = full_config.model_copy(update={"influxdb_admin_token": ""})
    with pytest.raises(ServiceEnvError, match="INFLUXDB_ADMIN_TOKEN"):
        _render_influxdb(config, full_env)


def test_qdrant_renders_only_the_api_key(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """One secret, under the name the compose file interpolates.

    `stacks/qdrant/docker-compose.yml` reads `${QDRANT_API_KEY:?}` and hands
    it to `QDRANT__SERVICE__API_KEY`; a renamed key here would stop the
    container at interpolation rather than silently misconfigure it.
    """
    from nexus_deploy.service_env import _render_qdrant

    rendered = _render_qdrant(full_config, full_env)
    assert rendered.env_vars == {"QDRANT_API_KEY": "qdrant-api-key"}


def test_qdrant_env_file_is_owner_only(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """0o600: the key is the only credential in front of every collection."""
    from nexus_deploy.service_env import _render_qdrant

    assert _render_qdrant(full_config, full_env).mode == 0o600


@pytest.mark.parametrize("empty", ["", None])
def test_qdrant_raises_on_empty_api_key(
    full_config: NexusConfig, full_env: BootstrapEnv, empty: str | None
) -> None:
    """Stricter than a courtesy: Qdrant treats an empty key as no key.

    Measured on v1.19.1 -- `QDRANT__SERVICE__API_KEY=""` logs a warning and
    `/collections` then answers 200 without authentication. Rendering the
    empty value would not fail anywhere visible; it would open the store.
    """
    from nexus_deploy.service_env import _render_qdrant

    config = full_config.model_copy(update={"qdrant_api_key": empty})
    with pytest.raises(ServiceEnvError, match="QDRANT_API_KEY"):
        _render_qdrant(config, full_env)


def test_qdrant_is_registered_in_specs() -> None:
    """The renderer only runs if a spec dispatches it."""
    from nexus_deploy.service_env import _SPECS, _render_qdrant

    specs = [s for s in _SPECS if s.service_name == "qdrant"]
    assert len(specs) == 1
    assert specs[0].render is _render_qdrant
    assert specs[0].enabled_check(["qdrant"]) is True
    assert specs[0].enabled_check(["weaviate"]) is False


def test_neo4j_renders_one_nexus_prefixed_secret(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """One key, and not NEO4J_-prefixed.

    The image turns every NEO4J_* variable into a neo4j.conf setting and
    refuses to start on an unknown one -- measured with NEO4J_PASSWORD:
    "Unrecognized setting. No declared setting with name: PASSWORD".
    """
    from nexus_deploy.service_env import _render_neo4j

    rendered = _render_neo4j(full_config, full_env)
    assert rendered.env_vars == {"NEXUS_NEO4J_PASSWORD": "neo4jAdminPw0123456789"}
    assert not any(key.startswith("NEO4J_") for key in rendered.env_vars)
    assert rendered.mode == 0o600


def test_neo4j_raises_on_empty_password(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """The compose file's `${VAR:?}` would stop the container too, but only
    this names the tofu output the value comes from."""
    from nexus_deploy.service_env import _render_neo4j

    config = full_config.model_copy(update={"neo4j_admin_password": ""})
    with pytest.raises(ServiceEnvError, match="NEO4J_ADMIN_PASSWORD is empty"):
        _render_neo4j(config, full_env)


def test_neo4j_rejects_a_password_neo4j_would_refuse(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Seven characters: the container exits at startup with "The minimum
    password length is 8 characters". Eight is accepted."""
    from nexus_deploy.service_env import _render_neo4j

    short = full_config.model_copy(update={"neo4j_admin_password": "abc1234"})
    with pytest.raises(ServiceEnvError, match="shorter than 8") as excinfo:
        _render_neo4j(short, full_env)
    assert "abc1234" not in str(excinfo.value)

    eight = full_config.model_copy(update={"neo4j_admin_password": "abcd1234"})
    assert _render_neo4j(eight, full_env).env_vars == {"NEXUS_NEO4J_PASSWORD": "abcd1234"}


@pytest.mark.parametrize(
    "password",
    [
        'abcd"efgh',
        "abcd'efgh",
        "abcd\\efgh",
        "abcd efgh",
        "abcd`efgh",
        "abcd$efgh",
        "abcd\nefgh",
    ],
)
def test_neo4j_rejects_a_password_the_hook_cannot_quote(
    full_config: NexusConfig, full_env: BootstrapEnv, password: str
) -> None:
    """The admin-setup hook embeds the password in a double-quoted Cypher
    literal, which is safe only for letters and digits. The error names the
    rule and never the value."""
    from nexus_deploy.service_env import _render_neo4j

    config = full_config.model_copy(update={"neo4j_admin_password": password})
    with pytest.raises(ServiceEnvError, match="letters and digits") as excinfo:
        _render_neo4j(config, full_env)
    assert password not in str(excinfo.value)


def test_nussknacker_renders_users_conf_with_the_generated_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """One account, ours, and none of the image's five demo accounts.

    The shipped users.conf defines admin/admin, reader/reader,
    writer/writer, deployer/deployer and demo/demo. Pointing
    AUTHENTICATION_USERS_FILE at this file replaces all of them, so the
    absence of those identities is the property worth pinning.
    """
    from nexus_deploy.service_env import _render_nussknacker

    rendered = _render_nussknacker(full_config, full_env)
    (sidecar,) = rendered.sidecars
    assert sidecar.relative_path == "users.conf"
    assert 'identity: "nexus-nussknacker"' in sidecar.content
    assert 'password: "nussknacker-admin-pw"' in sidecar.content
    for demo in ("admin", "reader", "writer", "deployer", "demo"):
        assert f'identity: "{demo}"' not in sidecar.content


def test_nussknacker_users_conf_is_owner_only(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """0o600 on both: the password is cleartext in the sidecar, and the
    .env sits beside it."""
    from nexus_deploy.service_env import _render_nussknacker

    rendered = _render_nussknacker(full_config, full_env)
    assert rendered.mode == 0o600
    assert rendered.sidecars[0].mode == 0o600


def test_nussknacker_renders_no_env_vars(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """Everything else is static and lives in the compose file. Pinned so
    a secret cannot arrive in the .env without a guard beside it."""
    from nexus_deploy.service_env import _render_nussknacker

    assert _render_nussknacker(full_config, full_env).env_vars == {}


def test_nussknacker_raises_on_empty_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Rendering an empty password would produce a valid HOCON file with
    `password: ""` -- the container would start and the account would be
    unusable, which is harder to notice than a failed deploy."""
    from nexus_deploy.service_env import _render_nussknacker

    config = full_config.model_copy(update={"nussknacker_admin_password": ""})
    with pytest.raises(ServiceEnvError, match="NUSSKNACKER_ADMIN_PASSWORD"):
        _render_nussknacker(config, full_env)


def test_nussknacker_escapes_the_password_for_hocon(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """A quote or backslash must not end the HOCON string early.

    `random_password.nussknacker_admin` sets `special = false`, so today
    the value is alphanumeric and this cannot bite -- but that is a
    coupling across two files, and a flag flip in the .tf would produce
    a users.conf that either fails to parse or authenticates something
    other than the password.
    """
    from nexus_deploy.service_env import _render_nussknacker

    config = full_config.model_copy(update={"nussknacker_admin_password": 'a"b\\c'})
    content = _render_nussknacker(config, full_env).sidecars[0].content
    assert '    password: "a\\"b\\\\c"' in content


# ---------------------------------------------------------------------------
# Unity Catalog
# ---------------------------------------------------------------------------


def _env_settings(text: str) -> dict[str, str]:
    """Parse a rendered .env into KEY -> value.

    Written because substring assertions on the raw text pass when they
    should not: `"R2_ACCOUNT_ID=abc123" in text` is true for the line
    `R2_ACCOUNT_ID=abc123.r2.cloudflarestorage.com`, so a mutation that
    dropped the derivation entirely left the test green. Caught by breaking
    the code on purpose, not by reading it.
    """
    out: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value
    return out


def test_unity_catalog_derives_the_account_id_from_the_r2_endpoint(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """R2_ACCOUNT_ID is derived, not carried as its own config field.

    Cloudflare builds the endpoint as
    ``https://<account id>.r2.cloudflarestorage.com`` and
    ``tofu/stack/outputs.tf`` composes it exactly that way, so a separate
    field would be a second source that can disagree with the first — with
    nothing to say which one is wrong. The generator signs the JWT's ``sub``
    with this value, and R2 rejects a wrong one at vend time.
    """
    config = full_config.model_copy(
        update={
            "unity_catalog_db_password": "ucpass",
            "r2_data_bucket": "lake-r2",
            "r2_data_endpoint": "https://abc123def456.r2.cloudflarestorage.com",
            "r2_data_access_key": "R2KEY",
            "r2_data_secret_key": "R2SECRET",
        }
    )
    render_all_env_files(config, full_env, ["unity-catalog"], stacks_dir=tmp_path)
    env = _env_settings((tmp_path / "unity-catalog" / ".env").read_text())

    assert env["R2_ACCOUNT_ID"] == "abc123def456"
    assert env["R2_DATA_BUCKET"] == "lake-r2"
    assert env["UNITY_CATALOG_DB_PASSWORD"] == "ucpass"


def test_unity_catalog_keeps_a_jurisdiction_bound_endpoint_host_intact(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """The audience host travels verbatim; only the account id is derived.

    Cloudflare serves jurisdiction-bound endpoints such as
    ``<account>.eu.r2.cloudflarestorage.com``. The generator signs the host as
    the JWT ``aud``, so rebuilding it from the account id would drop the ``eu``
    label — producing a token whose signature verifies locally and which R2
    refuses, which is the worst place for the difference to show up.
    """
    config = full_config.model_copy(
        update={
            "unity_catalog_db_password": "ucpass",
            "r2_data_bucket": "lake-r2",
            "r2_data_endpoint": "https://abc123def456.eu.r2.cloudflarestorage.com",
            "r2_data_access_key": "R2KEY",
            "r2_data_secret_key": "R2SECRET",
        }
    )
    render_all_env_files(config, full_env, ["unity-catalog"], stacks_dir=tmp_path)
    env = _env_settings((tmp_path / "unity-catalog" / ".env").read_text())

    assert env["R2_ACCOUNT_ID"] == "abc123def456"
    assert env["R2_DATA_ENDPOINT_HOST"] == "abc123def456.eu.r2.cloudflarestorage.com"


def test_unity_catalog_leaves_the_account_id_empty_for_a_foreign_endpoint(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """A non-R2 endpoint yields no account id, so the entrypoint refuses.

    The derivation is a string split, and a MinIO or Hetzner endpoint would
    otherwise hand it a first label that looks like an account id and is not
    — producing JWTs R2 would reject with an opaque 403 during CREATE TABLE,
    far from the cause.
    """
    config = full_config.model_copy(
        update={
            "unity_catalog_db_password": "ucpass",
            "r2_data_bucket": "lake",
            "r2_data_endpoint": "https://fsn1.your-objectstorage.com",
            "r2_data_access_key": "KEY",
            "r2_data_secret_key": "SECRET",
        }
    )
    render_all_env_files(config, full_env, ["unity-catalog"], stacks_dir=tmp_path)
    env = _env_settings((tmp_path / "unity-catalog" / ".env").read_text())

    assert env["R2_ACCOUNT_ID"] == ""
    # The bucket still travels: the entrypoint uses the pair to decide, and
    # a bucket without an account id is what makes it refuse loudly.
    assert env["R2_DATA_BUCKET"] == "lake"


def test_unity_catalog_refuses_an_empty_db_password(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """Same guard as Lakekeeper: an empty password leaves Postgres
    initialising with no auth and restart-looping, with a log line that
    names neither the stack nor the missing step."""
    config = full_config.model_copy(update={"unity_catalog_db_password": ""})
    with pytest.raises(ServiceEnvError, match="UNITY_CATALOG_DB_PASSWORD"):
        render_all_env_files(config, full_env, ["unity-catalog"], stacks_dir=tmp_path)


def test_spark_names_the_catalog_only_when_unity_catalog_is_enabled(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """The catalog block is conditional, and that is not cosmetic.

    ``spark.sql.catalog.unity`` pointing at a server that is not running
    fails the query rather than the session, but the pair it comes with
    does not: ``spark.sql.extensions`` and ``spark.sql.catalog.spark_catalog``
    are read at SparkSession construction. Writing them unconditionally
    would make every Spark session on a deployment without the catalog
    depend on jars whose only reason to exist is the catalog.
    """
    config = full_config.model_copy(
        update={
            "unity_catalog_db_password": "ucpass",
            "r2_data_bucket": "lake-r2",
            "r2_data_endpoint": "https://acct.r2.cloudflarestorage.com",
            "r2_data_access_key": "R2KEY",
            "r2_data_secret_key": "R2SECRET",
        }
    )

    def settings(text: str) -> dict[str, str]:
        """The file's actual settings, comments excluded.

        Substring-matching the whole file is what this test did first, and
        it failed: the rendered file EXPLAINS in a comment that
        `spark.sql.defaultCatalog` is deliberately unset, so `"..." not in
        text` was false for a key nothing sets. Parsing the settings is the
        only form of this assertion that means what it says.
        """
        out: dict[str, str] = {}
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, _, value = line.partition(" ")
            out[key] = value.strip()
        return out

    render_all_env_files(config, full_env, ["spark"], stacks_dir=tmp_path)
    without = settings((tmp_path / "spark" / "conf" / "spark-defaults.conf").read_text())
    assert not [k for k in without if k.startswith("spark.sql.")]

    render_all_env_files(config, full_env, ["spark", "unity-catalog"], stacks_dir=tmp_path)
    with_uc = settings((tmp_path / "spark" / "conf" / "spark-defaults.conf").read_text())
    # The SERVICE name, not the container name: `unity-catalog` is the
    # container, and compose does not make that a DNS alias on app-network.
    assert with_uc["spark.sql.catalog.unity.uri"] == "http://unitycatalog:8080"
    assert with_uc["spark.sql.catalog.unity"] == "io.unitycatalog.spark.UCSingleCatalog"
    assert with_uc["spark.sql.extensions"] == "io.delta.sql.DeltaSparkSessionExtension"
    # Unity Catalog rejects an s3a:// table location outright
    # (`Unsupported URI scheme: s3a`), so locations are s3:// and something
    # has to serve that scheme.
    assert with_uc["spark.hadoop.fs.s3.impl"] == "org.apache.hadoop.fs.s3a.S3AFileSystem"
    # Present with an empty value, which is not the same as absent: the
    # connector reads the property, and authorization is disabled server-side.
    assert with_uc["spark.sql.catalog.unity.token"] == ""
    # Not set on purpose: leaving Spark's own catalog as the default keeps
    # every existing notebook working.
    assert "spark.sql.defaultCatalog" not in with_uc


def test_spark_conf_hash_tracks_the_rendered_config(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """SPARK_CONF_HASH must change with the file and not otherwise.

    Spark parses spark-defaults.conf once, at process start. The compose file
    mounts the whole conf/ DIRECTORY, so editing a file inside it leaves the
    service definition identical and `docker compose up -d` does not recreate
    a running container — the cluster keeps the previous configuration while
    the deploy reports success.

    Measured on a live deployment before this existed: unity-catalog was
    enabled between two spin-ups, the second wrote the catalog block at 17:36,
    and spark-connect was still the container started at 17:30. Every query
    answered SCHEMA_NOT_FOUND until it was restarted by hand.

    Feeding the digest through .env makes the change visible to compose.
    Verified against a minimal stack in both directions: an unchanged .env
    left the container id untouched, a changed one produced a new container.
    """

    def render(**overrides: object) -> tuple[str, str]:
        config = full_config.model_copy(update=dict(overrides))
        render_all_env_files(config, full_env, ["spark"], stacks_dir=tmp_path)
        env = _env_settings((tmp_path / "spark" / ".env").read_text())
        conf = (tmp_path / "spark" / "conf" / "spark-defaults.conf").read_text()
        return env["SPARK_CONF_HASH"], conf

    base = {
        "unity_catalog_db_password": "ucpass",
        "r2_data_bucket": "lake-r2",
        "r2_data_endpoint": "https://acct.r2.cloudflarestorage.com",
        "r2_data_access_key": "R2KEY",
        "r2_data_secret_key": "R2SECRET",
    }

    first_hash, first_conf = render(**base)
    assert first_hash, "SPARK_CONF_HASH is missing from the rendered .env"

    # Same inputs -> same digest. Without this the containers would be
    # recreated on every deploy, which is the cost this design exists to avoid.
    again_hash, again_conf = render(**base)
    assert again_hash == first_hash
    assert again_conf == first_conf

    # A changed credential must move the digest. This is the case that was
    # silently broken: rotate the keys under a running Spark and object
    # storage goes dead with nothing reporting it.
    rotated_hash, rotated_conf = render(**{**base, "r2_data_secret_key": "ROTATED"})
    assert rotated_conf != first_conf
    assert rotated_hash != first_hash


def test_spark_conf_hash_moves_when_the_catalog_block_appears(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """Enabling unity-catalog between two spin-ups must recreate Spark.

    This is the exact sequence that produced the incident: spark and marimo
    first, unity-catalog in a second spin-up. The config gained the catalog
    block; the running container never saw it.
    """
    config = full_config.model_copy(
        update={
            "unity_catalog_db_password": "ucpass",
            "r2_data_bucket": "lake-r2",
            "r2_data_endpoint": "https://acct.r2.cloudflarestorage.com",
            "r2_data_access_key": "R2KEY",
            "r2_data_secret_key": "R2SECRET",
        }
    )

    render_all_env_files(config, full_env, ["spark"], stacks_dir=tmp_path)
    without = _env_settings((tmp_path / "spark" / ".env").read_text())["SPARK_CONF_HASH"]

    render_all_env_files(config, full_env, ["spark", "unity-catalog"], stacks_dir=tmp_path)
    with_uc = _env_settings((tmp_path / "spark" / ".env").read_text())["SPARK_CONF_HASH"]

    assert without != with_uc


def test_timescaledb_renders_only_its_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """One secret, and nothing else.

    Username, database, telemetry and tuning are fixed in the compose file
    rather than rendered here. Pinned so a second secret cannot arrive
    without a fail-fast guard beside it.
    """
    from nexus_deploy.service_env import _render_timescaledb

    rendered = _render_timescaledb(full_config, full_env)
    assert rendered.env_vars == {"TIMESCALEDB_PASSWORD": "timescaledb-pw"}


def test_timescaledb_env_file_is_owner_only(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """0o600: the file holds a superuser password in cleartext."""
    from nexus_deploy.service_env import _render_timescaledb

    assert _render_timescaledb(full_config, full_env).mode == 0o600


@pytest.mark.parametrize("value", ["", None])
def test_timescaledb_raises_on_missing_password(
    full_config: NexusConfig, full_env: BootstrapEnv, value: str | None
) -> None:
    """initdb would otherwise create a superuser with an empty password on
    a database every container on app-network can reach."""
    from nexus_deploy.service_env import _render_timescaledb

    config = full_config.model_copy(update={"timescaledb_password": value})
    with pytest.raises(ServiceEnvError, match="TIMESCALEDB_PASSWORD"):
        _render_timescaledb(config, full_env)


def test_timescaledb_is_dispatched_when_enabled(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """The renderer only matters if the spec table reaches it: without the
    EnvSpec entry, no .env is written and compose stops on the `:?` guard."""
    render_all_env_files(full_config, full_env, ["timescaledb"], stacks_dir=tmp_path)
    env_file = tmp_path / "timescaledb" / ".env"
    assert env_file.exists()
    assert "TIMESCALEDB_PASSWORD" in env_file.read_text()


def test_mongodb_renders_both_secrets(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """Root password and session secret, and nothing else.

    The username is set in the compose file rather than rendered here, so
    the key set stays at two. Pinned so a third secret cannot arrive
    without a fail-fast guard beside it.
    """
    from nexus_deploy.service_env import _render_mongodb

    rendered = _render_mongodb(full_config, full_env)
    assert rendered.env_vars == {
        "MONGODB_ROOT_PASSWORD": "mongodb-root-pw",
        "MONGODB_EXPRESS_SESSION_SECRET": "mongodb-express-session-secret",
    }


def test_mongodb_env_file_is_owner_only(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """0o600: the file holds the MongoDB root password in cleartext."""
    from nexus_deploy.service_env import _render_mongodb

    assert _render_mongodb(full_config, full_env).mode == 0o600


@pytest.mark.parametrize(
    ("field", "env_var"),
    [
        ("mongodb_root_password", "MONGODB_ROOT_PASSWORD"),
        ("mongodb_express_session_secret", "MONGODB_EXPRESS_SESSION_SECRET"),
    ],
)
def test_mongodb_raises_on_empty_secret(
    full_config: NexusConfig, full_env: BootstrapEnv, field: str, env_var: str
) -> None:
    """The compose file uses `${VAR:?}`, so an empty value stops the stack --
    but failing here names the tofu output, while failing there produces a
    compose interpolation error the operator has to trace back."""
    from nexus_deploy.service_env import _render_mongodb

    config = full_config.model_copy(update={field: ""})
    with pytest.raises(ServiceEnvError, match=env_var):
        _render_mongodb(config, full_env)


# ---------------------------------------------------------------------------
# Empty DOMAIN is refused once, in the dispatcher (#863)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("domain", ["", None, "   "])
@pytest.mark.parametrize("service", sorted(spec.service_name for spec in _SPECS))
def test_render_all_refuses_an_empty_domain_for_every_stack(
    full_config: NexusConfig,
    full_env: BootstrapEnv,
    tmp_path: Path,
    service: str,
    domain: str | None,
) -> None:
    """Parametrised over the spec table itself rather than a list of the
    stacks known to build a URL.

    Before #863 only Keycloak and Airflow guarded this, each in its own
    renderer, and thirteen renderers that call ``service_host`` did not. A
    hand-kept list of "stacks that need a domain" would be the same gap
    waiting for the next stack; deriving the cases from ``_SPECS`` means a
    new stack is covered the moment it is registered.
    """
    import dataclasses

    env = dataclasses.replace(full_env, domain=domain)
    with pytest.raises(ServiceEnvError, match="DOMAIN is empty"):
        render_all_env_files(full_config, env, [service], stacks_dir=tmp_path)


@pytest.mark.parametrize("domain", ["", "   "])
def test_render_all_writes_nothing_when_the_domain_is_empty(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path, domain: str
) -> None:
    """The guard runs before the loop, so a refusal leaves no partial state.

    Checked with every stack enabled at once: had the guard sat inside the
    loop, the stacks ahead of the first URL-building one would already have
    written their .env files.

    Grafana and LiteLLM are left out on purpose. Both load a template from
    ``stacks_dir`` before the loop and raise ``ServiceEnvError`` when it is
    missing -- which it is, in ``tmp_path``. With them enabled, removing the
    DOMAIN guard still made this test pass: the template error satisfied
    ``pytest.raises``, the loop never ran, and no file could be written
    either way. The ``match=`` is the second half of the same fix.
    """
    import dataclasses

    env = dataclasses.replace(full_env, domain=domain)
    needs_template = {"grafana", "litellm"}
    enabled = [spec.service_name for spec in _SPECS if spec.service_name not in needs_template]
    with pytest.raises(ServiceEnvError, match="DOMAIN is empty"):
        render_all_env_files(full_config, env, enabled, stacks_dir=tmp_path)
    assert list(tmp_path.rglob("*")) == []


def test_render_all_with_nothing_enabled_ignores_an_empty_domain(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """Nothing to render, nothing to protect: an empty ``enabled`` list stays a
    no-op rather than an error, so the guard refuses only calls that would
    actually write a bare hostname."""
    import dataclasses

    env = dataclasses.replace(full_env, domain="")
    result = render_all_env_files(full_config, env, [], stacks_dir=tmp_path)
    assert {r.status for r in result.services} == {"skipped-not-enabled"}


def test_render_all_empty_domain_error_names_single_enabled_service(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """When a single service is enabled, the error message names it directly."""
    import dataclasses

    env = dataclasses.replace(full_env, domain="")
    with pytest.raises(ServiceEnvError) as exc_info:
        render_all_env_files(full_config, env, ["kestra"], stacks_dir=tmp_path)
    assert "kestra enabled but DOMAIN is empty" in str(exc_info.value)


def test_render_all_empty_domain_error_lists_multiple_enabled_services(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """When multiple services are enabled, the error message lists them in sorted order."""
    import dataclasses

    env = dataclasses.replace(full_env, domain="   ")
    with pytest.raises(ServiceEnvError) as exc_info:
        render_all_env_files(full_config, env, ["planka", "kestra"], stacks_dir=tmp_path)
    err = str(exc_info.value)
    assert "Services are enabled (kestra, planka) but DOMAIN is empty" in err


# ---------------------------------------------------------------------------
# Cube — shared postgres password + its own API secret
# ---------------------------------------------------------------------------


def test_cube_renders_exactly_what_the_compose_file_reads(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_cube

    rendered = _render_cube(full_config, full_env)

    assert set(rendered.env_vars) == {"POSTGRES_PASSWORD", "CUBE_API_SECRET"}
    assert rendered.env_vars["POSTGRES_PASSWORD"] == full_config.postgres_password
    assert rendered.env_vars["CUBE_API_SECRET"] == full_config.cube_api_secret


def test_cube_env_is_not_world_readable(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """Both values in this file are credentials — the warehouse password, and
    the secret that signs every token Cube accepts. Anyone who can read it can
    mint one, so it follows the 0600 the other credential-bearing renderers
    use rather than the 0644 default."""
    from nexus_deploy.service_env import _render_cube

    assert _render_cube(full_config, full_env).mode == 0o600


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("postgres_password", "POSTGRES_PASSWORD"),
        ("cube_api_secret", "CUBE_API_SECRET"),
    ],
)
def test_cube_refuses_to_render_without_either_secret(
    full_config: NexusConfig, full_env: BootstrapEnv, field: str, expected: str
) -> None:
    """Failing here names the missing value. Failing later — at compose-up —
    names a container that cannot reach the warehouse it exists to describe,
    three phases away from the cause."""
    from nexus_deploy.service_env import _render_cube

    config = full_config.model_copy(update={field: ""})

    with pytest.raises(ServiceEnvError, match=expected):
        _render_cube(config, full_env)


# ---------------------------------------------------------------------------
# Data Contract Editor — redirect the test runner away from a third party
# ---------------------------------------------------------------------------


def test_datacontract_editor_points_tests_at_our_own_api(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The editor ships api.datacontract.com as its default test server and
    upstream hardcodes tests.enabled to true, so one click on Run Test sends
    the contract to a third party. TESTS_SERVER_URL overrides that."""
    from nexus_deploy.service_env import _render_datacontract_editor

    rendered = _render_datacontract_editor(full_config, full_env)

    assert set(rendered.env_vars) == {"TESTS_SERVER_URL"}
    url = rendered.env_vars["TESTS_SERVER_URL"]
    domain = full_env.domain
    assert domain, "the fixture must carry a domain for this assertion to mean anything"
    assert url.startswith("https://datacontract-api.")
    assert domain in url
    # The whole point: not the upstream default.
    assert "datacontract.com" not in url


def test_datacontract_editor_honours_the_subdomain_separator(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """A flat-subdomain tenant would otherwise get a hostname its edge does
    not route, which is a silent fall back to nothing rather than to the
    third party — but still wrong."""
    import dataclasses

    from nexus_deploy.service_env import _render_datacontract_editor

    env = dataclasses.replace(full_env, domain="user1.example.com", subdomain_separator="-")
    url = _render_datacontract_editor(full_config, env).env_vars["TESTS_SERVER_URL"]

    assert url == "https://datacontract-api-user1.example.com"


def test_datacontract_editor_env_carries_no_credential(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """A public hostname, so the 0644 default is right. Guard against a
    future edit that adds the API key here — it would land in the
    browser-readable config.json."""
    from nexus_deploy.service_env import _render_datacontract_editor

    rendered = _render_datacontract_editor(full_config, full_env)

    assert rendered.mode is None or rendered.mode == 0o644
    key = full_config.datacontract_api_key
    assert key, "an empty key is a substring of every string — the check below would be vacuous"
    assert key not in str(rendered.env_vars)


# ---------------------------------------------------------------------------
# Data Contract API — one key, and it is the only thing guarding the endpoints
# ---------------------------------------------------------------------------


def test_datacontract_api_renders_exactly_what_the_compose_file_reads(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_datacontract_api

    rendered = _render_datacontract_api(full_config, full_env)

    assert set(rendered.env_vars) == {"DATACONTRACT_API_KEY"}
    assert rendered.env_vars["DATACONTRACT_API_KEY"] == full_config.datacontract_api_key


def test_datacontract_api_env_is_not_world_readable(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The single value in this file is the only credential guarding an
    endpoint that is deliberately allowed to reach the stack's databases."""
    from nexus_deploy.service_env import _render_datacontract_api

    assert _render_datacontract_api(full_config, full_env).mode == 0o600


def test_datacontract_api_refuses_to_render_without_the_key(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The load-bearing test of this stack.

    The compose file sets ``DATACONTRACT_CLI_API_ALLOW_PRIVATE_NETWORK=true``
    so a contract can be tested against postgres, trino, lakekeeper and
    garage. That makes the service an SSRF-shaped capability by design, and
    Cloudflare Access covers its public hostname but not ``app-network``,
    where every other container can reach port 4242 directly.

    So an empty key must stop the deploy rather than produce
    ``DATACONTRACT_API_KEY=''`` — which the image accepts, and which turns
    every endpoint into an open one for anything on that network.
    """
    from nexus_deploy.service_env import _render_datacontract_api

    config = full_config.model_copy(update={"datacontract_api_key": ""})

    with pytest.raises(ServiceEnvError, match="DATACONTRACT_API_KEY"):
        _render_datacontract_api(config, full_env)


def test_datacontract_api_error_says_how_to_fix_it(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """A failure an operator cannot act on costs more than the silent
    version it replaced. The message names the Terraform resource that
    produces the value and the Infisical folder it lands in."""
    from nexus_deploy.service_env import _render_datacontract_api

    config = full_config.model_copy(update={"datacontract_api_key": ""})

    with pytest.raises(ServiceEnvError) as excinfo:
        _render_datacontract_api(config, full_env)

    message = str(excinfo.value)
    assert "random_password.datacontract_api_key" in message
    assert "/datacontract" in message


# ---------------------------------------------------------------------------
# DuckDB server — the Quack token is its whole access control
# ---------------------------------------------------------------------------


def test_duckdb_renders_exactly_what_the_compose_file_reads(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_duckdb

    rendered = _render_duckdb(full_config, full_env)

    assert set(rendered.env_vars) == {"DUCKDB_QUACK_TOKEN"}
    assert rendered.env_vars["DUCKDB_QUACK_TOKEN"] == full_config.duckdb_quack_token

    compose = (Path(__file__).parents[2] / "stacks" / "duckdb" / "docker-compose.yml").read_text()
    assert "DUCKDB_QUACK_TOKEN=${DUCKDB_QUACK_TOKEN}" in compose


def test_duckdb_env_is_not_world_readable(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """Whoever reads the token can run any SQL on the server."""
    from nexus_deploy.service_env import _render_duckdb

    assert _render_duckdb(full_config, full_env).mode == 0o600


def test_duckdb_refuses_to_render_without_the_token(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """An empty token never leaves the server open — ``quack_serve``
    rejects anything under four characters and ``-bail`` stops the
    container — but that surfaces as a restart loop after a green deploy.
    The render is where the cause can still be named."""
    from nexus_deploy.service_env import _render_duckdb

    config = full_config.model_copy(update={"duckdb_quack_token": ""})

    with pytest.raises(ServiceEnvError) as excinfo:
        _render_duckdb(config, full_env)

    message = str(excinfo.value)
    assert "DUCKDB_QUACK_TOKEN" in message
    assert "random_password.duckdb_quack_token" in message
    assert "/duckdb" in message


def test_cassandra_renders_one_nexus_prefixed_secret(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """One key, and deliberately not CASSANDRA_-prefixed: the image's
    entrypoint substitutes CASSANDRA_<key> variables into cassandra.yaml,
    and a name that happened to collide would rewrite a setting."""
    from nexus_deploy.service_env import _render_cassandra

    rendered = _render_cassandra(full_config, full_env)
    assert rendered.env_vars == {"NEXUS_CASSANDRA_PASSWORD": full_config.cassandra_admin_password}
    assert not any(key.startswith("CASSANDRA_") for key in rendered.env_vars)
    assert rendered.mode == 0o600


def test_cassandra_raises_on_empty_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """With no password the hook would create a role nobody can log in as
    and then drop the only account that could."""
    from nexus_deploy.service_env import _render_cassandra

    config = full_config.model_copy(update={"cassandra_admin_password": ""})
    with pytest.raises(ServiceEnvError, match="CASSANDRA_ADMIN_PASS"):
        _render_cassandra(config, full_env)


def test_cassandra_rejects_a_password_the_hook_would_mangle(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The admin hook embeds the value in a single-quoted CQL string
    literal, which only holds while random_password.cassandra_admin keeps
    `special = false`. A quote in the value would end the literal."""
    from nexus_deploy.service_env import _render_cassandra

    quoted = full_config.model_copy(update={"cassandra_admin_password": "abc'def"})
    with pytest.raises(ServiceEnvError, match=r"outside \[A-Za-z0-9\]") as excinfo:
        _render_cassandra(quoted, full_env)
    assert "abc'def" not in str(excinfo.value)

    plain = full_config.model_copy(update={"cassandra_admin_password": "abcDEF123"})
    assert _render_cassandra(plain, full_env).env_vars == {"NEXUS_CASSANDRA_PASSWORD": "abcDEF123"}


def test_append_forgejo_workspace_block_keeps_a_restricted_mode(tmp_path: Path) -> None:
    """The append must not widen a file another renderer locked down.

    streamlit and shiny are rendered 0600 because they carry the shared
    PostgreSQL password, and this helper then rewrites the same file to
    add FORGEJO_PASSWORD. A fixed 0644 here silently made both readable
    to every account on the server.
    """
    stacks = tmp_path / "stacks"
    for svc, mode in (("streamlit", 0o600), ("jupyter", 0o644)):
        (stacks / svc).mkdir(parents=True)
        env = stacks / svc / ".env"
        env.write_text("POSTGRES_PASSWORD=secret\n")
        env.chmod(mode)

    cfg = ForgejoWorkspaceConfig(
        forgejo_repo_url="http://forgejo:3000/admin/repo",
        forgejo_username="admin",
        forgejo_password="pw",
        git_author_name="admin",
        git_author_email="admin@example.com",
        repo_name="repo",
    )
    append_forgejo_workspace_block(cfg, ["streamlit", "jupyter"], stacks_dir=stacks)

    assert "FORGEJO_PASSWORD=pw" in (stacks / "streamlit" / ".env").read_text()
    assert (stacks / "streamlit" / ".env").stat().st_mode & 0o777 == 0o600
    # The other targets render at the default and must stay there.
    assert (stacks / "jupyter" / ".env").stat().st_mode & 0o777 == 0o644


# ---------------------------------------------------------------------------
# The two app-server renderers — deliberately NOT fail-fast
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("service", ["streamlit", "shiny"])
def test_app_servers_render_the_shared_postgres_password(
    service: str, full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Both carry one value and lock the file down for it.

    Cube reads the same password and fails fast without it; these two do
    not, and that difference is the point: an app that never opens a
    database is a normal thing to host here.
    """
    from nexus_deploy import service_env

    render = getattr(service_env, f"_render_{service.replace('-', '_')}")
    rendered = render(full_config, full_env)

    assert rendered.env_vars == {"POSTGRES_PASSWORD": full_config.postgres_password}
    assert rendered.mode == 0o600


@pytest.mark.parametrize("service", ["streamlit", "shiny"])
def test_app_servers_still_render_without_a_database(
    service: str, full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """An empty password must NOT abort the deployment — the .env still has
    to exist, because append_forgejo_workspace_block skips a service whose
    file does not, and the workspace clone would then never happen."""
    from nexus_deploy import service_env

    render = getattr(service_env, f"_render_{service.replace('-', '_')}")
    config = full_config.model_copy(update={"postgres_password": ""})

    assert render(config, full_env).env_vars == {"POSTGRES_PASSWORD": ""}


def test_both_app_servers_receive_the_forgejo_block(
    full_config: NexusConfig, full_env: BootstrapEnv, tmp_path: Path
) -> None:
    """The renderers exist so this append has a file to write into."""
    from nexus_deploy.service_env import _FORGEJO_APPEND_TARGETS

    assert {"streamlit", "shiny"} <= set(_FORGEJO_APPEND_TARGETS)


# ---------------------------------------------------------------------------
# Hive Metastore — fail-fast on its database, permissive about object storage
# ---------------------------------------------------------------------------


def test_hive_metastore_renders_its_database_and_object_storage(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The R2 half is load-bearing: the metastore resolves a table's
    LOCATION at CREATE time, EXTERNAL or not, so an s3a:// table needs
    credentials here and not only in the engine that queries it."""
    from nexus_deploy.service_env import _render_hive_metastore

    rendered = _render_hive_metastore(full_config, full_env)

    assert rendered.env_vars == {
        "HIVE_DB_PASSWORD": full_config.hive_db_password,
        "R2_ENDPOINT": full_config.r2_data_endpoint,
        "R2_ACCESS_KEY": full_config.r2_data_access_key,
        "R2_SECRET_KEY": full_config.r2_data_secret_key,
    }
    assert rendered.mode == 0o600


def test_hive_metastore_raises_on_an_empty_database_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_hive_metastore

    config = full_config.model_copy(update={"hive_db_password": ""})
    with pytest.raises(ServiceEnvError, match="HIVE_DB_PASS"):
        _render_hive_metastore(config, full_env)


def test_hive_metastore_tolerates_no_object_storage(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """A metastore with a local warehouse and no object store is a
    reasonable thing to run, so missing R2 is not a reason to abort."""
    from nexus_deploy.service_env import _render_hive_metastore

    config = full_config.model_copy(
        update={"r2_data_endpoint": "", "r2_data_access_key": "", "r2_data_secret_key": ""}
    )
    rendered = _render_hive_metastore(config, full_env)

    assert rendered.env_vars["HIVE_DB_PASSWORD"] == full_config.hive_db_password
    assert rendered.env_vars["R2_ENDPOINT"] == ""


# ---------------------------------------------------------------------------
# MindsDB — the password is a security boundary, not a convenience
# ---------------------------------------------------------------------------


def test_mindsdb_renders_both_accounts(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    from nexus_deploy.service_env import _render_mindsdb

    rendered = _render_mindsdb(full_config, full_env)

    assert rendered.env_vars == {
        "MINDSDB_PASSWORD": full_config.mindsdb_password,
        "MINDSDB_DB_PASSWORD": full_config.mindsdb_db_password,
    }
    assert rendered.mode == 0o600


@pytest.mark.parametrize("field", ["mindsdb_password", "mindsdb_db_password"])
def test_mindsdb_raises_on_either_empty_password(
    field: str, full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Without MINDSDB_PASSWORD the SQL endpoint answers unauthenticated
    requests and the MySQL wire accepts `mindsdb` with an empty password —
    an SQL engine that can open connections to every other database here."""
    from nexus_deploy.service_env import _render_mindsdb

    config = full_config.model_copy(update={field: ""})
    with pytest.raises(ServiceEnvError, match="MINDSDB"):
        _render_mindsdb(config, full_env)


# ---------------------------------------------------------------------------
# Hue — three values, and all three matter
# ---------------------------------------------------------------------------


def test_hue_renders_its_key_its_database_and_its_engines(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_hue

    rendered = _render_hue(full_config, full_env)

    assert rendered.env_vars == {
        "HUE_SECRET_KEY": full_config.hue_secret_key,
        "HUE_DB_PASSWORD": full_config.hue_db_password,
        "HUE_DOMAIN": f"hue.{full_env.domain}",
        "POSTGRES_PASSWORD": full_config.postgres_password,
        "CLICKHOUSE_PASSWORD": full_config.clickhouse_admin_password,
    }
    assert rendered.mode == 0o600


@pytest.mark.parametrize(
    ("field", "match"),
    [
        ("hue_secret_key", "HUE_SECRET_KEY"),
        ("hue_db_password", "HUE_DB_PASS"),
        ("hue_admin_password", "HUE_ADMIN_PASS"),
    ],
)
def test_hue_raises_on_each_missing_secret(
    field: str, match: str, full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The admin password is checked here even though it is the HOOK that
    carries it: empty, the hook reports skipped-not-ready and says nothing
    else, and Hue hands the superuser account to the first visitor."""
    from nexus_deploy.service_env import _render_hue

    config = full_config.model_copy(update={field: ""})
    with pytest.raises(ServiceEnvError, match=match):
        _render_hue(config, full_env)


def test_hue_tolerates_engines_that_are_not_deployed(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """An interpreter whose stack is disabled shows a connection error in
    the editor. That is the right outcome, not a reason to abort."""
    from nexus_deploy.service_env import _render_hue

    config = full_config.model_copy(
        update={"postgres_password": "", "clickhouse_admin_password": ""}
    )
    rendered = _render_hue(config, full_env)

    assert rendered.env_vars["HUE_SECRET_KEY"] == full_config.hue_secret_key
    assert rendered.env_vars["POSTGRES_PASSWORD"] == ""
    assert rendered.env_vars["CLICKHOUSE_PASSWORD"] == ""


# ---------------------------------------------------------------------------
# Apicurio — the hostname is load-bearing, not cosmetic
# ---------------------------------------------------------------------------


def _env_with(full_env: BootstrapEnv, **overrides: str) -> BootstrapEnv:
    """BootstrapEnv is a frozen dataclass without a public replace helper;
    this is the same rebuild the grafana tests above do inline."""
    return BootstrapEnv(
        **{**{k: getattr(full_env, k) for k in full_env.__dataclass_fields__}, **overrides}
    )


def test_apicurio_renders_its_database_and_the_hostname_its_ui_calls(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """APICURIO_DOMAIN ends up in REGISTRY_API_URL, which the UI writes into
    config.js and the BROWSER then calls. Empty, the UI loads and can reach
    nothing — which reads as a broken registry, not a missing variable."""
    from nexus_deploy.service_env import _render_apicurio

    rendered = _render_apicurio(full_config, full_env)

    assert rendered.env_vars["APICURIO_DB_PASSWORD"] == full_config.apicurio_db_password
    assert rendered.env_vars["APICURIO_DOMAIN"].startswith("apicurio")
    assert str(full_env.domain) in rendered.env_vars["APICURIO_DOMAIN"]
    assert rendered.mode == 0o600


def test_apicurio_honours_the_subdomain_separator(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """A multi-tenant fork sets `-`, and the flat hostname is what its
    certificate covers — the same composition Lakekeeper and MLflow use."""
    from nexus_deploy.service_env import _render_apicurio

    env = _env_with(full_env, subdomain_separator="-")
    host = _render_apicurio(full_config, env).env_vars["APICURIO_DOMAIN"]

    assert host.startswith("apicurio-"), host
    assert "apicurio." not in host, host


@pytest.mark.parametrize(
    ("field", "is_env", "match"),
    [
        ("apicurio_db_password", False, "APICURIO_DB_PASS"),
        ("domain", True, "DOMAIN"),
    ],
)
def test_apicurio_raises_on_each_missing_input(
    field: str, is_env: bool, match: str, full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_apicurio

    config, env = full_config, full_env
    if is_env:
        env = _env_with(full_env, **{field: ""})
    else:
        config = full_config.model_copy(update={field: ""})
    with pytest.raises(ServiceEnvError, match=match):
        _render_apicurio(config, env)


def test_hue_renders_the_origin_django_will_trust(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """HUE_DOMAIN becomes Django's CSRF_TRUSTED_ORIGINS. Empty, every POST
    including the login is refused with "Origin checking failed", which the
    user meets as a bare "CSRF error" page."""
    from nexus_deploy.service_env import _render_hue

    assert _render_hue(full_config, full_env).env_vars["HUE_DOMAIN"] == f"hue.{full_env.domain}"

    flat = _env_with(full_env, subdomain_separator="-")
    assert _render_hue(full_config, flat).env_vars["HUE_DOMAIN"].startswith("hue-")


def test_hue_raises_without_a_domain(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    """No domain means no trusted origin, which means a Hue nobody can log
    into — a deployment not worth completing."""
    from nexus_deploy.service_env import _render_hue

    with pytest.raises(ServiceEnvError, match="DOMAIN"):
        _render_hue(full_config, _env_with(full_env, domain=""))


# ---------------------------------------------------------------------------
# Langflow, Label Studio, Memgraph
# ---------------------------------------------------------------------------


def test_langflow_superuser_is_the_stack_user(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_langflow

    config = full_config.model_copy(
        update={"langflow_superuser_password": "lf-pw", "langflow_secret_key": "lf-key"}
    )
    rendered = _render_langflow(config, full_env)
    assert rendered.env_vars == {
        "LANGFLOW_SUPERUSER": "user@example.com",
        "LANGFLOW_SUPERUSER_PASSWORD": "lf-pw",
        "LANGFLOW_SECRET_KEY": "lf-key",
    }
    assert rendered.mode == 0o600


def test_langflow_refuses_an_empty_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_langflow

    config = full_config.model_copy(
        update={"langflow_superuser_password": "", "langflow_secret_key": "lf-key"}
    )
    with pytest.raises(ServiceEnvError, match="LANGFLOW_SUPERUSER_PASSWORD"):
        _render_langflow(config, full_env)


@pytest.mark.parametrize(
    ("key", "usable"),
    [
        ("lf-key", True),  # under 32: Langflow hashes it
        ("a" * 31, True),
        ("a" * 43, True),  # what tofu generates: decodes to 32 bytes
        ("a" * 44, False),  # the padded form of 43 chars + one more
        ("a" * 48, False),  # the old length: decodes to 36 bytes
        ("a" * 42 + "!", False),  # not base64
    ],
)
def test_langflow_key_must_be_one_fernet_accepts(
    full_config: NexusConfig, full_env: BootstrapEnv, key: str, usable: bool
) -> None:
    """A 48-character key passed the empty-check but broke every
    credential save in Langflow; such a key fails the render instead."""
    from nexus_deploy.service_env import _render_langflow

    config = full_config.model_copy(
        update={"langflow_superuser_password": "lf-pw", "langflow_secret_key": key}
    )
    if usable:
        assert _render_langflow(config, full_env).env_vars["LANGFLOW_SECRET_KEY"] == key
    else:
        with pytest.raises(ServiceEnvError, match="cannot save a credential"):
            _render_langflow(config, full_env)


def test_label_studio_url_follows_the_subdomain_separator(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """The URL feeds CSRF_TRUSTED_ORIGINS: on a class stack (separator
    "-") a dot-form origin would refuse every login with a 403."""
    from dataclasses import replace

    from nexus_deploy.service_env import _render_label_studio

    config = full_config.model_copy(
        update={"label_studio_admin_password": "ls-pw", "label_studio_user_token": "ls-token"}
    )
    env = replace(full_env, domain="alice.example.com", subdomain_separator="-")
    rendered = _render_label_studio(config, env)
    assert rendered.env_vars["LABEL_STUDIO_URL"] == "https://label-studio-alice.example.com"
    assert rendered.env_vars["LABEL_STUDIO_USERNAME"] == "user@example.com"
    assert rendered.mode == 0o600


@pytest.mark.parametrize("missing", ["label_studio_admin_password", "label_studio_user_token"])
def test_label_studio_refuses_missing_credentials(
    full_config: NexusConfig, full_env: BootstrapEnv, missing: str
) -> None:
    from nexus_deploy.service_env import _render_label_studio

    values = {"label_studio_admin_password": "ls-pw", "label_studio_user_token": "ls-token"}
    values[missing] = ""
    with pytest.raises(ServiceEnvError, match="Label Studio"):
        _render_label_studio(full_config.model_copy(update=values), full_env)


def test_label_studio_refuses_an_empty_domain(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from dataclasses import replace

    from nexus_deploy.service_env import _render_label_studio

    config = full_config.model_copy(
        update={"label_studio_admin_password": "ls-pw", "label_studio_user_token": "ls-token"}
    )
    with pytest.raises(ServiceEnvError, match="CSRF"):
        _render_label_studio(config, replace(full_env, domain=""))


def test_memgraph_renders_and_refuses_an_empty_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_memgraph

    rendered = _render_memgraph(
        full_config.model_copy(update={"memgraph_password": "mg"}), full_env
    )
    assert rendered.env_vars == {"MEMGRAPH_PASSWORD": "mg"}
    with pytest.raises(ServiceEnvError, match="MEMGRAPH_PASS"):
        _render_memgraph(full_config.model_copy(update={"memgraph_password": ""}), full_env)


def test_open_webui_admin_is_the_stack_user(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from dataclasses import replace

    from nexus_deploy.service_env import _render_ollama

    config = full_config.model_copy(
        update={"open_webui_admin_password": "ow-pw", "open_webui_secret_key": "ow-key"}
    )
    env = replace(full_env, domain="alice.example.com", subdomain_separator="-")
    rendered = _render_ollama(config, env)
    assert rendered.env_vars == {
        "OPEN_WEBUI_ADMIN_EMAIL": "user@example.com",
        "OPEN_WEBUI_ADMIN_PASSWORD": "ow-pw",
        "OPEN_WEBUI_SECRET_KEY": "ow-key",
        "OPEN_WEBUI_URL": "https://ollama-alice.example.com",
    }
    assert rendered.mode == 0o600


def test_open_webui_refuses_an_empty_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_ollama

    config = full_config.model_copy(
        update={"open_webui_admin_password": "", "open_webui_secret_key": "ow-key"}
    )
    with pytest.raises(ServiceEnvError, match="OPEN_WEBUI_ADMIN_PASSWORD"):
        _render_ollama(config, full_env)


def test_flowise_renders_the_owner_and_its_public_url(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from dataclasses import replace

    from nexus_deploy.service_env import _render_flowise

    config = full_config.model_copy(
        update={"flowise_db_password": "fw-db", "flowise_admin_password": "Fw-Pass1"}
    )
    env = replace(full_env, domain="alice.example.com", subdomain_separator="-")
    rendered = _render_flowise(config, env)
    assert rendered.env_vars == {
        "FLOWISE_DB_PASSWORD": "fw-db",
        "FLOWISE_ADMIN_EMAIL": "user@example.com",
        "FLOWISE_ADMIN_PASSWORD": "Fw-Pass1",
        "FLOWISE_URL": "https://flowise-alice.example.com",
    }
    assert rendered.mode == 0o600


def test_flowise_refuses_an_empty_owner_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Without it flowise-init cannot claim the instance and the first
    visitor would become owner."""
    from nexus_deploy.service_env import _render_flowise

    config = full_config.model_copy(
        update={"flowise_db_password": "fw-db", "flowise_admin_password": ""}
    )
    with pytest.raises(ServiceEnvError, match="FLOWISE_ADMIN_PASSWORD"):
        _render_flowise(config, full_env)


def test_bytebase_renders_the_admin_and_its_external_url(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from dataclasses import replace

    from nexus_deploy.service_env import _render_bytebase

    config = full_config.model_copy(
        update={"bytebase_db_password": "bbdb1", "bytebase_admin_password": "BbPass1"}
    )
    env = replace(full_env, domain="alice.example.com", subdomain_separator="-")
    rendered = _render_bytebase(config, env)
    assert rendered.env_vars == {
        "BYTEBASE_DB_PASSWORD": "bbdb1",
        "BYTEBASE_ADMIN_EMAIL": "user@example.com",
        "BYTEBASE_ADMIN_PASSWORD": "BbPass1",
        "BYTEBASE_URL": "https://bytebase-alice.example.com",
    }
    assert rendered.mode == 0o600


def test_bytebase_refuses_an_empty_admin_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Without it bytebase-init cannot claim the admin, and the first
    visitor to sign up would become it."""
    from nexus_deploy.service_env import _render_bytebase

    config = full_config.model_copy(
        update={"bytebase_db_password": "bbdb1", "bytebase_admin_password": ""}
    )
    with pytest.raises(ServiceEnvError, match="BYTEBASE_ADMIN_PASSWORD"):
        _render_bytebase(config, full_env)


@pytest.mark.parametrize(
    "email",
    ['a"b@example.com', "a\\b@example.com", "a b@example.com", "not-an-email", "a@localhost"],
)
def test_bytebase_refuses_an_email_it_cannot_put_into_json(
    full_config: NexusConfig, full_env: BootstrapEnv, email: str
) -> None:
    """bytebase-init builds its sign-up JSON with printf, so a quote,
    backslash or whitespace in the email would break the request."""
    from dataclasses import replace

    from nexus_deploy.service_env import _render_bytebase

    config = full_config.model_copy(
        update={"bytebase_db_password": "bbdb1", "bytebase_admin_password": "BbPass1"}
    )
    env = replace(full_env, forgejo_user_email=email)
    with pytest.raises(ServiceEnvError, match="admin email"):
        _render_bytebase(config, env)


def test_hasura_renders_and_refuses_an_empty_admin_secret(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Without an admin secret Hasura serves its whole API, schema changes
    included, to anyone who reaches it."""
    from nexus_deploy.service_env import _render_hasura

    config = full_config.model_copy(
        update={"hasura_db_password": "hsdb1", "hasura_admin_secret": "hssecret1"}
    )
    rendered = _render_hasura(config, full_env)
    assert rendered.env_vars == {"HASURA_DB_PASSWORD": "hsdb1", "HASURA_ADMIN_SECRET": "hssecret1"}
    assert rendered.mode == 0o600

    with pytest.raises(ServiceEnvError, match="HASURA_ADMIN_SECRET"):
        _render_hasura(config.model_copy(update={"hasura_admin_secret": ""}), full_env)


@pytest.mark.parametrize(
    ("renderer", "update", "name"),
    [
        ("_render_bytebase", {"bytebase_db_password": "a b"}, "BYTEBASE_DB_PASSWORD"),
        ("_render_bytebase", {"bytebase_admin_password": 'a"b'}, "BYTEBASE_ADMIN_PASSWORD"),
        ("_render_hasura", {"hasura_db_password": "a@b"}, "HASURA_DB_PASSWORD"),
        ("_render_valkey", {"valkey_password": "a b"}, "VALKEY_PASS"),
    ],
)
def test_secrets_embedded_in_urls_or_config_must_be_alphanumeric(
    full_config: NexusConfig,
    full_env: BootstrapEnv,
    renderer: str,
    update: dict[str, str],
    name: str,
) -> None:
    """Each of these lands in a connection URL, a printf-built JSON body or
    an unquoted config line, where a space, quote or @ changes the meaning.
    The error names the variable and never echoes the value."""
    from nexus_deploy import service_env

    config = full_config.model_copy(
        update={
            "bytebase_db_password": "bbdb",
            "bytebase_admin_password": "BbPass1",
            "hasura_db_password": "hsdb",
            "hasura_admin_secret": "hssecret",
            "valkey_password": "vkpass",
            **update,
        }
    )
    with pytest.raises(ServiceEnvError, match=name) as excinfo:
        getattr(service_env, renderer)(config, full_env)
    assert next(iter(update.values())) not in str(excinfo.value)


def test_valkey_renders_and_refuses_an_empty_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_valkey

    config = full_config.model_copy(update={"valkey_password": "vkpass1"})
    rendered = _render_valkey(config, full_env)
    assert rendered.env_vars == {"VALKEY_PASSWORD": "vkpass1"}
    assert rendered.mode == 0o600

    with pytest.raises(ServiceEnvError, match="VALKEY_PASS"):
        _render_valkey(config.model_copy(update={"valkey_password": ""}), full_env)


def test_open_notebook_renders_its_public_url_and_secrets(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """API_URL is the public URL: left unset, the browser would call
    <host>:5055, which the tunnel does not route."""
    from dataclasses import replace

    from nexus_deploy.service_env import _render_open_notebook

    config = full_config.model_copy(
        update={
            "open_notebook_password": "on-pw",
            "open_notebook_encryption_key": "on-key",
            "open_notebook_db_password": "on-db",
        }
    )
    env = replace(full_env, domain="alice.example.com", subdomain_separator="-")
    rendered = _render_open_notebook(config, env)
    assert rendered.env_vars["OPEN_NOTEBOOK_URL"] == "https://open-notebook-alice.example.com"
    assert rendered.env_vars["OPEN_NOTEBOOK_PASSWORD"] == "on-pw"
    assert rendered.mode == 0o600


@pytest.mark.parametrize(
    ("enabled", "expected"),
    [(["open-notebook"], ""), (["open-notebook", "crawl4ai"], "http://crawl4ai:11235")],
)
def test_open_notebook_uses_crawl4ai_only_when_it_is_deployed(
    full_config: NexusConfig,
    full_env: BootstrapEnv,
    tmp_path: Path,
    enabled: list[str],
    expected: str,
) -> None:
    """Through render_all_env_files, so the dispatch that passes the flag
    is covered, not only the renderer."""
    from nexus_deploy.service_env import render_all_env_files

    config = full_config.model_copy(
        update={
            "open_notebook_password": "on-pw",
            "open_notebook_encryption_key": "on-key",
            "open_notebook_db_password": "on-db",
        }
    )
    (tmp_path / "open-notebook").mkdir()
    render_all_env_files(config, full_env, enabled, stacks_dir=tmp_path)
    lines = (tmp_path / "open-notebook" / ".env").read_text().splitlines()
    assert f"CRAWL4AI_API_URL={expected}" in lines


def test_open_notebook_refuses_to_run_without_a_password(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """Open Notebook without a password runs with authentication off."""
    from nexus_deploy.service_env import _render_open_notebook

    config = full_config.model_copy(
        update={
            "open_notebook_password": "",
            "open_notebook_encryption_key": "on-key",
            "open_notebook_db_password": "on-db",
        }
    )
    with pytest.raises(ServiceEnvError, match="OPEN_NOTEBOOK_PASSWORD"):
        _render_open_notebook(config, full_env)


def test_nifi_allows_exactly_its_public_host(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    """nifi-proxy passes the tunnel's Host on as X-ProxyHost, and NiFi
    refuses (421) any host not on this list -- measured locally."""
    from dataclasses import replace

    from nexus_deploy.service_env import _render_nifi

    config = full_config.model_copy(
        update={"nifi_password": "a" * 24, "nifi_sensitive_props_key": "b" * 32}
    )
    env = replace(full_env, domain="alice.example.com", subdomain_separator="-")
    rendered = _render_nifi(config, env)
    assert rendered.env_vars["NIFI_PROXY_HOSTS"] == "nifi-alice.example.com"
    assert rendered.env_vars["NIFI_USERNAME"] == "user@example.com"
    assert rendered.mode == 0o600


@pytest.mark.parametrize(
    "update",
    [
        {"nifi_password": "", "nifi_sensitive_props_key": "b" * 32},
        {"nifi_password": "short", "nifi_sensitive_props_key": "b" * 32},
        {"nifi_password": "a" * 24, "nifi_sensitive_props_key": "short"},
    ],
)
def test_nifi_refuses_credentials_it_would_replace(
    full_config: NexusConfig, full_env: BootstrapEnv, update: dict[str, str]
) -> None:
    """Under 12 characters NiFi swaps in a random login it only logs."""
    from nexus_deploy.service_env import _render_nifi

    with pytest.raises(ServiceEnvError, match="NiFi"):
        _render_nifi(full_config.model_copy(update=update), full_env)


def test_starrocks_refuses_a_passwordless_root(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy.service_env import _render_starrocks

    rendered = _render_starrocks(
        full_config.model_copy(update={"starrocks_root_password": "s"}), full_env
    )
    assert rendered.env_vars == {"STARROCKS_ROOT_PASSWORD": "s"}
    with pytest.raises(ServiceEnvError, match="STARROCKS_ROOT_PASS"):
        _render_starrocks(full_config.model_copy(update={"starrocks_root_password": ""}), full_env)
    # start.sh embeds it in SQL quotes.
    for bad in ("pw'; DROP USER root; --", "pässwort1"):
        with pytest.raises(ServiceEnvError, match="alphanumeric"):
            _render_starrocks(
                full_config.model_copy(update={"starrocks_root_password": bad}), full_env
            )


# ---------------------------------------------------------------------------
# ParadeDB, Docling Serve, Lightdash, Ray, Mathesar
# ---------------------------------------------------------------------------

_FIVE_SECRETS = {
    "paradedb_password": "pdpass1",
    "docling_api_key": "dockey1",
    "lightdash_db_password": "lddb1",
    "lightdash_secret": "ldsecret1",
    "lightdash_s3_password": "lds3pw1",
    "lightdash_admin_password": "LdPass1",
    "ray_auth_token": "raytoken1",
    "mathesar_db_password": "mtdb1",
    "mathesar_secret_key": "mtsecret1",
    "mathesar_admin_password": "MtPass1",
}


def test_five_new_stacks_render_their_env(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    from dataclasses import replace

    from nexus_deploy import service_env

    config = full_config.model_copy(update=_FIVE_SECRETS)
    env = replace(full_env, domain="alice.example.com", subdomain_separator="-")
    expected = {
        "_render_paradedb": {"PARADEDB_PASSWORD": "pdpass1"},
        "_render_docling": {"DOCLING_API_KEY": "dockey1"},
        "_render_lightdash": {
            "LIGHTDASH_DB_PASSWORD": "lddb1",
            "LIGHTDASH_SECRET": "ldsecret1",
            "LIGHTDASH_S3_PASSWORD": "lds3pw1",
            "LIGHTDASH_ADMIN_PASSWORD": "LdPass1",
            "LIGHTDASH_ADMIN_EMAIL": "user@example.com",
            "LIGHTDASH_URL": "https://lightdash-alice.example.com",
        },
        "_render_ray": {"RAY_AUTH_TOKEN": "raytoken1"},
        "_render_mathesar": {
            "MATHESAR_DB_PASSWORD": "mtdb1",
            "MATHESAR_SECRET_KEY": "mtsecret1",
            "MATHESAR_ADMIN_PASSWORD": "MtPass1",
            "MATHESAR_ADMIN_EMAIL": "user@example.com",
            "MATHESAR_HOST": "mathesar-alice.example.com",
        },
    }
    for renderer, env_vars in expected.items():
        rendered = getattr(service_env, renderer)(config, env)
        assert rendered.env_vars == env_vars, renderer
        assert rendered.mode == 0o600, renderer


@pytest.mark.parametrize(
    ("renderer", "field", "name"),
    [
        ("_render_paradedb", "paradedb_password", "PARADEDB_PASSWORD"),
        ("_render_docling", "docling_api_key", "DOCLING_API_KEY"),
        ("_render_lightdash", "lightdash_db_password", "LIGHTDASH_DB_PASSWORD"),
        ("_render_lightdash", "lightdash_secret", "LIGHTDASH_SECRET"),
        ("_render_lightdash", "lightdash_s3_password", "LIGHTDASH_S3_PASSWORD"),
        ("_render_lightdash", "lightdash_admin_password", "LIGHTDASH_ADMIN_PASSWORD"),
        ("_render_ray", "ray_auth_token", "RAY_AUTH_TOKEN"),
        ("_render_mathesar", "mathesar_db_password", "MATHESAR_DB_PASSWORD"),
        ("_render_mathesar", "mathesar_secret_key", "MATHESAR_SECRET_KEY"),
        ("_render_mathesar", "mathesar_admin_password", "MATHESAR_ADMIN_PASSWORD"),
    ],
)
@pytest.mark.parametrize("bad", ["", "a b", 'a"b'])
def test_five_new_stacks_refuse_empty_or_non_alphanumeric_secrets(
    full_config: NexusConfig,
    full_env: BootstrapEnv,
    renderer: str,
    field: str,
    name: str,
    bad: str,
) -> None:
    """An empty value would start the stack without a password, token or
    admin; a non-alphanumeric one would break the connection setting, JSON
    body or header it lands in. The error names the key, never the value."""
    from nexus_deploy import service_env

    config = full_config.model_copy(update={**_FIVE_SECRETS, field: bad})
    with pytest.raises(ServiceEnvError, match=name) as excinfo:
        getattr(service_env, renderer)(config, full_env)
    if bad:
        assert bad not in str(excinfo.value)


@pytest.mark.parametrize("renderer", ["_render_lightdash", "_render_mathesar"])
@pytest.mark.parametrize(
    "email",
    ['a"b@example.com', "a\\b@example.com", "a b@example.com", "not-an-email", "a@localhost"],
)
def test_admin_claiming_stacks_refuse_an_unusable_email(
    full_config: NexusConfig, full_env: BootstrapEnv, renderer: str, email: str
) -> None:
    """The init containers send the email in JSON or to Django; a quote,
    backslash or whitespace breaks that, and a bare word is refused there."""
    from dataclasses import replace

    from nexus_deploy import service_env

    config = full_config.model_copy(update=_FIVE_SECRETS)
    with pytest.raises(ServiceEnvError, match="admin email"):
        getattr(service_env, renderer)(config, replace(full_env, forgejo_user_email=email))


# ---------------------------------------------------------------------------
# Dremio, AnythingLLM, SQL Server, Conduit
# ---------------------------------------------------------------------------

_SIX_SECRETS = {
    "dremio_admin_password": "DrPass1",
    "anythingllm_password": "AlPass1",
    "anythingllm_jwt_secret": "aljwt1",
    "mssql_sa_password": "SaPass12",
    "mssql_password": "NxPass12",
    "conduit_api_token": "cdtoken1",
}


def test_dremio_anythingllm_mssql_conduit_render_their_env(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update=_SIX_SECRETS)
    expected = {
        "_render_dremio": {
            "DREMIO_ADMIN_PASSWORD": "DrPass1",
            "DREMIO_ADMIN_EMAIL": "user@example.com",
        },
        "_render_anythingllm": {
            "ANYTHINGLLM_PASSWORD": "AlPass1",
            "ANYTHINGLLM_JWT_SECRET": "aljwt1",
        },
        "_render_mssql": {"MSSQL_SA_PASSWORD": "SaPass12", "MSSQL_PASSWORD": "NxPass12"},
        "_render_conduit": {"CONDUIT_API_TOKEN": "cdtoken1"},
    }
    for renderer, env_vars in expected.items():
        rendered = getattr(service_env, renderer)(config, full_env)
        assert rendered.env_vars == env_vars, renderer
        assert rendered.mode == 0o600, renderer


@pytest.mark.parametrize(
    ("renderer", "field", "name"),
    [
        ("_render_dremio", "dremio_admin_password", "DREMIO_ADMIN_PASSWORD"),
        ("_render_anythingllm", "anythingllm_password", "ANYTHINGLLM_PASSWORD"),
        ("_render_anythingllm", "anythingllm_jwt_secret", "ANYTHINGLLM_JWT_SECRET"),
        ("_render_mssql", "mssql_sa_password", "MSSQL_SA_PASSWORD"),
        ("_render_mssql", "mssql_password", "MSSQL_PASSWORD"),
        ("_render_conduit", "conduit_api_token", "CONDUIT_API_TOKEN"),
    ],
)
@pytest.mark.parametrize("bad", ["", "a b", "a'b"])
def test_dremio_anythingllm_mssql_conduit_refuse_bad_secrets(
    full_config: NexusConfig,
    full_env: BootstrapEnv,
    renderer: str,
    field: str,
    name: str,
    bad: str,
) -> None:
    """Empty would start without a password or token; a quote or space
    would break the JSON body or the T-SQL string it lands in."""
    from nexus_deploy import service_env

    config = full_config.model_copy(update={**_SIX_SECRETS, field: bad})
    with pytest.raises(ServiceEnvError, match=name) as excinfo:
        getattr(service_env, renderer)(config, full_env)
    if bad:
        assert bad not in str(excinfo.value)


@pytest.mark.parametrize("weak", ["alllowercase1", "ALLUPPER1", "NoDigitsHere"])
def test_mssql_refuses_a_password_its_policy_rejects(
    full_config: NexusConfig, full_env: BootstrapEnv, weak: str
) -> None:
    """SQL Server would not start with it; the deploy names the cause."""
    from nexus_deploy.service_env import _render_mssql

    config = full_config.model_copy(update={**_SIX_SECRETS, "mssql_password": weak})
    with pytest.raises(ServiceEnvError, match="MSSQL_PASSWORD") as excinfo:
        _render_mssql(config, full_env)
    assert weak not in str(excinfo.value)


@pytest.mark.parametrize("email", ['a"b@example.com', "not-an-email"])
def test_dremio_refuses_an_unusable_admin_email(
    full_config: NexusConfig, full_env: BootstrapEnv, email: str
) -> None:
    from dataclasses import replace

    from nexus_deploy.service_env import _render_dremio

    config = full_config.model_copy(update=_SIX_SECRETS)
    with pytest.raises(ServiceEnvError, match="admin email"):
        _render_dremio(config, replace(full_env, forgejo_user_email=email))


# ---------------------------------------------------------------------------
# RabbitMQ, Mosquitto, Node-RED, MySQL, RStudio
# ---------------------------------------------------------------------------

_SEVEN_SECRETS = {
    "rabbitmq_password": "RbPass1",
    "mosquitto_password": "MqPass1",
    "node_red_admin_password": "NrPass1",
    "node_red_credential_secret": "nrsecret1",
    "mysql_root_password": "MyRoot1",
    "mysql_password": "MyPass1",
    "rstudio_password": "RsPass1",
}


def test_messaging_iot_stacks_render_their_env(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update=_SEVEN_SECRETS)
    expected = {
        "_render_rabbitmq": {"RABBITMQ_PASSWORD": "RbPass1"},
        "_render_mosquitto": {"MOSQUITTO_PASSWORD": "MqPass1"},
        "_render_node_red": {
            "NODE_RED_ADMIN_PASSWORD": "NrPass1",
            "NODE_RED_CREDENTIAL_SECRET": "nrsecret1",
        },
        "_render_mysql": {"MYSQL_ROOT_PASSWORD": "MyRoot1", "MYSQL_PASSWORD": "MyPass1"},
        "_render_rstudio": {"RSTUDIO_PASSWORD": "RsPass1"},
    }
    for renderer, env_vars in expected.items():
        rendered = getattr(service_env, renderer)(config, full_env)
        assert rendered.env_vars == env_vars, renderer
        assert rendered.mode == 0o600, renderer


@pytest.mark.parametrize(
    ("renderer", "field", "name"),
    [
        ("_render_rabbitmq", "rabbitmq_password", "RABBITMQ_PASSWORD"),
        ("_render_mosquitto", "mosquitto_password", "MOSQUITTO_PASSWORD"),
        ("_render_node_red", "node_red_admin_password", "NODE_RED_ADMIN_PASSWORD"),
        ("_render_node_red", "node_red_credential_secret", "NODE_RED_CREDENTIAL_SECRET"),
        ("_render_mysql", "mysql_root_password", "MYSQL_ROOT_PASSWORD"),
        ("_render_mysql", "mysql_password", "MYSQL_PASSWORD"),
        ("_render_rstudio", "rstudio_password", "RSTUDIO_PASSWORD"),
    ],
)
@pytest.mark.parametrize("bad", ["", "a b", "a'b"])
def test_messaging_iot_stacks_refuse_bad_secrets(
    full_config: NexusConfig,
    full_env: BootstrapEnv,
    renderer: str,
    field: str,
    name: str,
    bad: str,
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update={**_SEVEN_SECRETS, field: bad})
    with pytest.raises(ServiceEnvError, match=name) as excinfo:
        getattr(service_env, renderer)(config, full_env)
    if bad:
        assert bad not in str(excinfo.value)


# ---------------------------------------------------------------------------
# NATS, OpenBao, Jena Fuseki, Zeppelin
# ---------------------------------------------------------------------------

_FOUR_STACK_SECRETS = {
    "nats_password": "NaPass1",
    "openbao_unseal_key": "0123456789abcdef" * 4,
    "openbao_admin_password": "BaoPass1",
    "jena_fuseki_admin_password": "FuPass1",
    "zeppelin_admin_password": "ZePass1",
}


def test_nats_openbao_fuseki_zeppelin_render_their_env(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update=_FOUR_STACK_SECRETS)
    expected = {
        "_render_nats": {"NATS_PASSWORD": "NaPass1"},
        "_render_openbao": {
            "OPENBAO_UNSEAL_KEY": "0123456789abcdef" * 4,
            "OPENBAO_ADMIN_PASSWORD": "BaoPass1",
        },
        "_render_jena_fuseki": {"FUSEKI_ADMIN_PASSWORD": "FuPass1"},
        "_render_zeppelin": {
            "ZEPPELIN_ADMIN_PASSWORD": "ZePass1",
            "ZEPPELIN_ALLOWED_ORIGINS": "https://"
            + service_host("zeppelin", full_env.domain or "", full_env.subdomain_separator),
        },
    }
    for renderer, env_vars in expected.items():
        rendered = getattr(service_env, renderer)(config, full_env)
        assert rendered.env_vars == env_vars, renderer
        assert rendered.mode == 0o600, renderer


@pytest.mark.parametrize(
    ("renderer", "field", "name"),
    [
        ("_render_nats", "nats_password", "NATS_PASSWORD"),
        ("_render_openbao", "openbao_unseal_key", "OPENBAO_UNSEAL_KEY"),
        ("_render_openbao", "openbao_admin_password", "OPENBAO_ADMIN_PASSWORD"),
        ("_render_jena_fuseki", "jena_fuseki_admin_password", "FUSEKI_ADMIN_PASSWORD"),
        ("_render_zeppelin", "zeppelin_admin_password", "ZEPPELIN_ADMIN_PASSWORD"),
    ],
)
@pytest.mark.parametrize("bad", ["", "a b", "a'b"])
def test_nats_openbao_fuseki_zeppelin_refuse_bad_secrets(
    full_config: NexusConfig,
    full_env: BootstrapEnv,
    renderer: str,
    field: str,
    name: str,
    bad: str,
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update={**_FOUR_STACK_SECRETS, field: bad})
    with pytest.raises(ServiceEnvError, match=name) as excinfo:
        getattr(service_env, renderer)(config, full_env)
    if bad:
        assert bad not in str(excinfo.value)


@pytest.mark.parametrize(
    "key",
    [
        "0123456789abcdef" * 2,  # 16 bytes: too short for AES-256
        "0123456789abcdef" * 5,  # 40 bytes
        "0123456789ABCDEF" * 4,  # random_id.hex is lower case
        "g123456789abcdef" * 4,  # not hex
    ],
)
def test_openbao_refuses_a_seal_key_that_is_not_32_hex_bytes(
    full_config: NexusConfig, full_env: BootstrapEnv, key: str
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update={**_FOUR_STACK_SECRETS, "openbao_unseal_key": key})
    with pytest.raises(ServiceEnvError, match="64 hex characters") as excinfo:
        service_env._render_openbao(config, full_env)
    assert key not in str(excinfo.value)


# ---------------------------------------------------------------------------
# SearXNG, SurrealDB, BookStack
# ---------------------------------------------------------------------------

_SEARCH_WIKI_SECRETS = {
    "searxng_secret": "SxSecret1",
    "surrealdb_password": "SrPass1",
    "bookstack_app_key": "a" * 32,
    "bookstack_db_password": "BsDb1",
    "bookstack_db_root_password": "BsRoot1",
    "bookstack_admin_password": "BsAdmin1",
}


def test_searxng_surrealdb_bookstack_render_their_env(
    full_config: NexusConfig, full_env: BootstrapEnv
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update=_SEARCH_WIKI_SECRETS)
    assert service_env._render_searxng(config, full_env).env_vars == {"SEARXNG_SECRET": "SxSecret1"}
    assert service_env._render_surrealdb(config, full_env).env_vars == {
        "SURREALDB_PASSWORD": "SrPass1"
    }
    rendered = service_env._render_bookstack(config, full_env)
    assert rendered.mode == 0o600
    from nexus_deploy.config import service_host
    from nexus_deploy.infisical import stack_user_email

    host = service_host("bookstack", full_env.domain or "", full_env.subdomain_separator)
    assert rendered.env_vars == {
        "BOOKSTACK_APP_KEY": "a" * 32,
        "BOOKSTACK_DB_PASSWORD": "BsDb1",
        "BOOKSTACK_DB_ROOT_PASSWORD": "BsRoot1",
        "BOOKSTACK_ADMIN_PASSWORD": "BsAdmin1",
        "BOOKSTACK_ADMIN_EMAIL": stack_user_email(full_env),
        "BOOKSTACK_APP_URL": f"https://{host}",
    }


@pytest.mark.parametrize(
    ("renderer", "field", "name"),
    [
        ("_render_searxng", "searxng_secret", "SEARXNG_SECRET"),
        ("_render_surrealdb", "surrealdb_password", "SURREALDB_PASSWORD"),
        ("_render_bookstack", "bookstack_app_key", "BOOKSTACK_APP_KEY"),
        ("_render_bookstack", "bookstack_db_password", "BOOKSTACK_DB_PASSWORD"),
        ("_render_bookstack", "bookstack_db_root_password", "BOOKSTACK_DB_ROOT_PASSWORD"),
        ("_render_bookstack", "bookstack_admin_password", "BOOKSTACK_ADMIN_PASSWORD"),
    ],
)
@pytest.mark.parametrize("bad", ["", "a b", "a'b"])
def test_searxng_surrealdb_bookstack_refuse_bad_secrets(
    full_config: NexusConfig,
    full_env: BootstrapEnv,
    renderer: str,
    field: str,
    name: str,
    bad: str,
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update={**_SEARCH_WIKI_SECRETS, field: bad})
    with pytest.raises(ServiceEnvError, match=name) as excinfo:
        getattr(service_env, renderer)(config, full_env)
    if bad:
        assert bad not in str(excinfo.value)


@pytest.mark.parametrize("key", ["a" * 31, "a" * 33, "a" * 64])
def test_bookstack_refuses_an_app_key_that_is_not_32_characters(
    full_config: NexusConfig, full_env: BootstrapEnv, key: str
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update={**_SEARCH_WIKI_SECRETS, "bookstack_app_key": key})
    with pytest.raises(ServiceEnvError, match="32 characters") as excinfo:
        service_env._render_bookstack(config, full_env)
    assert key not in str(excinfo.value)


# ---------------------------------------------------------------------------
# DragonflyDB, Oracle Database Free, ArcadeDB, Milvus, Apache Fluss, Apache Pinot,
# Apache Druid, DataHub
# ---------------------------------------------------------------------------

_SET_A_SECRETS = {
    "dragonfly_password": "DfPass1",
    "oracle_password": "OraApp1",
    "oracle_system_password": "OraSys1",
    "arcadedb_password": "ArcUser1",
    "arcadedb_root_password": "ArcRoot1",
    "milvus_password": "MilUser1",
    "milvus_root_password": "MilRoot1",
    "fluss_password": "Fluss1",
    "pinot_password": "Pinot1",
    "druid_admin_password": "DdDruidAdminPassword",
    "druid_system_password": "DdDruidSystemPassword",
    "druid_db_password": "DdDruidDbPassword",
    "datahub_admin_password": "DdDatahubAdminPassword",
    "datahub_db_password": "DdDatahubDbPassword",
    "datahub_secret": "DdDatahubSecret",
    "datahub_system_client_secret": "DdDatahubSystemClientSecret",
    "datahub_token_signing_key": "DdDatahubTokenSigningKey",
    "datahub_token_salt": "DdDatahubTokenSalt",
    "datahub_encryption_key": "DdDatahubEncryptionKey",
}


def test_set_a_stacks_render_their_env(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update=_SET_A_SECRETS)
    expected = {
        "_render_dragonfly": {"DRAGONFLY_PASSWORD": "DfPass1"},
        "_render_oracle": {"ORACLE_PASSWORD": "OraApp1", "ORACLE_SYSTEM_PASSWORD": "OraSys1"},
        "_render_arcadedb": {"ARCADEDB_PASSWORD": "ArcUser1", "ARCADEDB_ROOT_PASSWORD": "ArcRoot1"},
        "_render_milvus": {"MILVUS_PASSWORD": "MilUser1", "MILVUS_ROOT_PASSWORD": "MilRoot1"},
        "_render_fluss": {"FLUSS_PASSWORD": "Fluss1"},
        "_render_pinot": {"PINOT_PASSWORD": "Pinot1"},
        "_render_druid": {
            "DRUID_ADMIN_PASSWORD": "DdDruidAdminPassword",
            "DRUID_SYSTEM_PASSWORD": "DdDruidSystemPassword",
            "DRUID_DB_PASSWORD": "DdDruidDbPassword",
        },
        "_render_datahub": {
            "DATAHUB_ADMIN_PASSWORD": "DdDatahubAdminPassword",
            "DATAHUB_DB_PASSWORD": "DdDatahubDbPassword",
            "DATAHUB_SECRET": "DdDatahubSecret",
            "DATAHUB_SYSTEM_CLIENT_SECRET": "DdDatahubSystemClientSecret",
            "DATAHUB_TOKEN_SERVICE_SIGNING_KEY": "DdDatahubTokenSigningKey",
            "DATAHUB_TOKEN_SERVICE_SALT": "DdDatahubTokenSalt",
            "DATAHUB_ENCRYPTION_KEY": "DdDatahubEncryptionKey",
        },
    }
    for renderer, env_vars in expected.items():
        rendered = getattr(service_env, renderer)(config, full_env)
        assert rendered.env_vars == env_vars, renderer
        assert rendered.mode == 0o600, renderer


@pytest.mark.parametrize(
    ("renderer", "field", "name"),
    [
        ("_render_dragonfly", "dragonfly_password", "DRAGONFLY_PASSWORD"),
        ("_render_oracle", "oracle_password", "ORACLE_PASSWORD"),
        ("_render_oracle", "oracle_system_password", "ORACLE_SYSTEM_PASSWORD"),
        ("_render_arcadedb", "arcadedb_password", "ARCADEDB_PASSWORD"),
        ("_render_arcadedb", "arcadedb_root_password", "ARCADEDB_ROOT_PASSWORD"),
        ("_render_milvus", "milvus_password", "MILVUS_PASSWORD"),
        ("_render_milvus", "milvus_root_password", "MILVUS_ROOT_PASSWORD"),
        ("_render_fluss", "fluss_password", "FLUSS_PASSWORD"),
        ("_render_pinot", "pinot_password", "PINOT_PASSWORD"),
        ("_render_druid", "druid_admin_password", "DRUID_ADMIN_PASSWORD"),
        ("_render_druid", "druid_system_password", "DRUID_SYSTEM_PASSWORD"),
        ("_render_druid", "druid_db_password", "DRUID_DB_PASSWORD"),
        ("_render_datahub", "datahub_admin_password", "DATAHUB_ADMIN_PASSWORD"),
        ("_render_datahub", "datahub_db_password", "DATAHUB_DB_PASSWORD"),
        ("_render_datahub", "datahub_secret", "DATAHUB_SECRET"),
        ("_render_datahub", "datahub_system_client_secret", "DATAHUB_SYSTEM_CLIENT_SECRET"),
        ("_render_datahub", "datahub_token_signing_key", "DATAHUB_TOKEN_SERVICE_SIGNING_KEY"),
        ("_render_datahub", "datahub_token_salt", "DATAHUB_TOKEN_SERVICE_SALT"),
        ("_render_datahub", "datahub_encryption_key", "DATAHUB_ENCRYPTION_KEY"),
    ],
)
@pytest.mark.parametrize("bad", ["", "a b", "a'b"])
def test_set_a_stacks_refuse_bad_secrets(
    full_config: NexusConfig,
    full_env: BootstrapEnv,
    renderer: str,
    field: str,
    name: str,
    bad: str,
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update={**_SET_A_SECRETS, field: bad})
    with pytest.raises(ServiceEnvError, match=name) as excinfo:
        getattr(service_env, renderer)(config, full_env)
    if bad:
        assert bad not in str(excinfo.value)


def test_set_a_stacks_are_registered() -> None:
    from nexus_deploy import service_env

    names = {spec.service_name for spec in service_env._SPECS}
    assert {
        "dragonfly",
        "oracle",
        "arcadedb",
        "milvus",
        "fluss",
        "pinot",
        "druid",
        "datahub",
    } <= names


# ---------------------------------------------------------------------------
# Baserow, Directus, Grist, Arize Phoenix, ZenML
# ---------------------------------------------------------------------------

_SET_B_SECRETS = {
    "baserow_admin_password": "BrAdmin1",
    "directus_secret": "DxSecret1",
    "directus_admin_password": "DxAdmin1",
    "directus_db_password": "DxDb1",
    "grist_session_secret": "GrSecret1",
    "phoenix_secret": "p1" + "x" * 40,
    "phoenix_admin_password": "PxAdmin1",
    "zenml_admin_password": "ZnAdmin1",
    "zenml_jwt_secret": "ZnJwt1",
    "zenml_encryption_key": "ZnEnc1",
}


def test_set_b_stacks_render_their_env(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    from nexus_deploy import service_env
    from nexus_deploy.config import service_host
    from nexus_deploy.infisical import stack_user_email

    config = full_config.model_copy(update=_SET_B_SECRETS)
    email = stack_user_email(full_env)

    def url(name: str) -> str:
        return "https://" + service_host(name, full_env.domain or "", full_env.subdomain_separator)

    expected = {
        "_render_baserow": {
            "BASEROW_ADMIN_PASSWORD": "BrAdmin1",
            "BASEROW_ADMIN_EMAIL": email,
            "BASEROW_URL": url("baserow"),
            "BASEROW_HOST": url("baserow").removeprefix("https://"),
        },
        "_render_directus": {
            "DIRECTUS_SECRET": "DxSecret1",
            "DIRECTUS_ADMIN_PASSWORD": "DxAdmin1",
            "DIRECTUS_DB_PASSWORD": "DxDb1",
            "DIRECTUS_ADMIN_EMAIL": email,
            "DIRECTUS_URL": url("directus"),
        },
        "_render_grist": {
            "GRIST_SESSION_SECRET": "GrSecret1",
            "GRIST_ADMIN_EMAIL": email,
            "GRIST_URL": url("grist"),
        },
        "_render_phoenix": {
            "PHOENIX_SECRET": "p1" + "x" * 40,
            "PHOENIX_ADMIN_PASSWORD": "PxAdmin1",
            "PHOENIX_URL": url("phoenix"),
        },
        "_render_zenml": {
            "ZENML_ADMIN_PASSWORD": "ZnAdmin1",
            "ZENML_JWT_SECRET": "ZnJwt1",
            "ZENML_ENCRYPTION_KEY": "ZnEnc1",
            "ZENML_URL": url("zenml"),
        },
    }
    for renderer, env_vars in expected.items():
        rendered = getattr(service_env, renderer)(config, full_env)
        assert rendered.env_vars == env_vars, renderer
        assert rendered.mode == 0o600, renderer


@pytest.mark.parametrize(
    ("renderer", "field", "name"),
    [
        ("_render_baserow", "baserow_admin_password", "BASEROW_ADMIN_PASSWORD"),
        ("_render_directus", "directus_secret", "DIRECTUS_SECRET"),
        ("_render_directus", "directus_admin_password", "DIRECTUS_ADMIN_PASSWORD"),
        ("_render_directus", "directus_db_password", "DIRECTUS_DB_PASSWORD"),
        ("_render_grist", "grist_session_secret", "GRIST_SESSION_SECRET"),
        ("_render_phoenix", "phoenix_secret", "PHOENIX_SECRET"),
        ("_render_phoenix", "phoenix_admin_password", "PHOENIX_ADMIN_PASSWORD"),
        ("_render_zenml", "zenml_admin_password", "ZENML_ADMIN_PASSWORD"),
        ("_render_zenml", "zenml_jwt_secret", "ZENML_JWT_SECRET"),
        ("_render_zenml", "zenml_encryption_key", "ZENML_ENCRYPTION_KEY"),
    ],
)
@pytest.mark.parametrize("bad", ["", "a b", "a'b"])
def test_set_b_stacks_refuse_bad_secrets(
    full_config: NexusConfig,
    full_env: BootstrapEnv,
    renderer: str,
    field: str,
    name: str,
    bad: str,
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update={**_SET_B_SECRETS, field: bad})
    with pytest.raises(ServiceEnvError, match=name) as excinfo:
        getattr(service_env, renderer)(config, full_env)
    if bad:
        assert bad not in str(excinfo.value)


@pytest.mark.parametrize("secret", ["p1" + "x" * 29, "P1" + "X" * 40, "px" + "x" * 40])
def test_phoenix_refuses_a_secret_it_would_reject(
    full_config: NexusConfig, full_env: BootstrapEnv, secret: str
) -> None:
    """Too short, no lowercase letter, no digit: Phoenix would not start."""
    from nexus_deploy import service_env

    config = full_config.model_copy(update={**_SET_B_SECRETS, "phoenix_secret": secret})
    with pytest.raises(ServiceEnvError, match="PHOENIX_SECRET") as excinfo:
        service_env._render_phoenix(config, full_env)
    assert secret not in str(excinfo.value)


@pytest.mark.parametrize("renderer", ["_render_baserow", "_render_directus", "_render_grist"])
def test_set_b_admin_logins_need_a_usable_email(
    full_config: NexusConfig, full_env: BootstrapEnv, renderer: str
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update=_SET_B_SECRETS)
    env = dataclasses.replace(full_env, forgejo_user_email="", admin_email="not-an-email")
    with pytest.raises(ServiceEnvError, match="admin email"):
        getattr(service_env, renderer)(config, env)


def test_set_b_stacks_are_registered() -> None:
    from nexus_deploy import service_env

    names = {spec.service_name for spec in service_env._SPECS}
    assert {"baserow", "directus", "grist", "phoenix", "zenml"} <= names


# ---------------------------------------------------------------------------
# DataOps TestGen, Entropy Data, Marmot, Evidently, ODD Platform
# ---------------------------------------------------------------------------

_B64_32 = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="  # base64 of 32 bytes

_SET_C_SECRETS = {
    "testgen_password": "TgAdmin1",
    "testgen_decrypt_salt": "TgSalt1",
    "testgen_decrypt_password": "TgDec1",
    "testgen_jwt_key": _B64_32,
    "testgen_db_password": "TgDb1",
    "entropy_data_db_password": "EdDb1",
    "marmot_admin_password": "MmAdmin1",
    "marmot_db_password": "MmDb1",
    "marmot_encryption_key": _B64_32,
    "evidently_secret": "EvSecret1",
    "odd_platform_password": "OddAdmin1",
    "odd_platform_db_password": "OddDb1",
}


def test_set_c_stacks_render_their_env(full_config: NexusConfig, full_env: BootstrapEnv) -> None:
    from nexus_deploy import service_env
    from nexus_deploy.config import service_host
    from nexus_deploy.infisical import stack_user_email

    config = full_config.model_copy(update=_SET_C_SECRETS)

    def url(name: str) -> str:
        return "https://" + service_host(name, full_env.domain or "", full_env.subdomain_separator)

    expected = {
        "_render_testgen": {
            "TESTGEN_PASSWORD": "TgAdmin1",
            "TESTGEN_DECRYPT_SALT": "TgSalt1",
            "TESTGEN_DECRYPT_PASSWORD": "TgDec1",
            "TESTGEN_DB_PASSWORD": "TgDb1",
            "TESTGEN_JWT_KEY": _B64_32,
            "TESTGEN_URL": url("testgen"),
        },
        "_render_entropy_data": {
            "ENTROPY_DATA_DB_PASSWORD": "EdDb1",
            "ENTROPY_DATA_ADMIN_EMAIL": stack_user_email(full_env),
            "ENTROPY_DATA_URL": url("entropy-data"),
        },
        "_render_marmot": {
            "MARMOT_ADMIN_PASSWORD": "MmAdmin1",
            "MARMOT_DB_PASSWORD": "MmDb1",
            "MARMOT_ENCRYPTION_KEY": _B64_32,
            "MARMOT_URL": url("marmot"),
        },
        "_render_evidently": {"EVIDENTLY_SECRET": "EvSecret1"},
        "_render_odd_platform": {
            "ODD_PLATFORM_PASSWORD": "OddAdmin1",
            "ODD_PLATFORM_DB_PASSWORD": "OddDb1",
        },
    }
    for renderer, env_vars in expected.items():
        rendered = getattr(service_env, renderer)(config, full_env)
        assert rendered.env_vars == env_vars, renderer
        assert rendered.mode == 0o600, renderer


@pytest.mark.parametrize(
    ("renderer", "field", "name"),
    [
        ("_render_testgen", "testgen_password", "TESTGEN_PASSWORD"),
        ("_render_testgen", "testgen_decrypt_salt", "TESTGEN_DECRYPT_SALT"),
        ("_render_testgen", "testgen_decrypt_password", "TESTGEN_DECRYPT_PASSWORD"),
        ("_render_testgen", "testgen_db_password", "TESTGEN_DB_PASSWORD"),
        ("_render_entropy_data", "entropy_data_db_password", "ENTROPY_DATA_DB_PASSWORD"),
        ("_render_marmot", "marmot_admin_password", "MARMOT_ADMIN_PASSWORD"),
        ("_render_marmot", "marmot_db_password", "MARMOT_DB_PASSWORD"),
        ("_render_evidently", "evidently_secret", "EVIDENTLY_SECRET"),
        ("_render_odd_platform", "odd_platform_password", "ODD_PLATFORM_PASSWORD"),
        ("_render_odd_platform", "odd_platform_db_password", "ODD_PLATFORM_DB_PASSWORD"),
    ],
)
@pytest.mark.parametrize("bad", ["", "a b", "a'b"])
def test_set_c_stacks_refuse_bad_secrets(
    full_config: NexusConfig,
    full_env: BootstrapEnv,
    renderer: str,
    field: str,
    name: str,
    bad: str,
) -> None:
    from nexus_deploy import service_env

    config = full_config.model_copy(update={**_SET_C_SECRETS, field: bad})
    with pytest.raises(ServiceEnvError, match=name) as excinfo:
        getattr(service_env, renderer)(config, full_env)
    if bad:
        assert bad not in str(excinfo.value)


@pytest.mark.parametrize(
    ("renderer", "field", "name"),
    [
        ("_render_testgen", "testgen_jwt_key", "TESTGEN_JWT_KEY"),
        ("_render_marmot", "marmot_encryption_key", "MARMOT_ENCRYPTION_KEY"),
    ],
)
@pytest.mark.parametrize(
    "bad",
    ["", "not base64!", "MDEyMzQ1Njc4OWFiY2RlZg==", "abcdefghijklmnopqrstuvwxyz012345"],
)
def test_set_c_keys_must_be_base64_of_32_bytes(
    full_config: NexusConfig,
    full_env: BootstrapEnv,
    renderer: str,
    field: str,
    name: str,
    bad: str,
) -> None:
    """Empty, not base64, 16 bytes, and 32 characters that decode to 24."""
    from nexus_deploy import service_env

    config = full_config.model_copy(update={**_SET_C_SECRETS, field: bad})
    with pytest.raises(ServiceEnvError, match=name) as excinfo:
        getattr(service_env, renderer)(config, full_env)
    if bad:
        assert bad not in str(excinfo.value)


def test_set_c_stacks_are_registered() -> None:
    from nexus_deploy import service_env

    names = {spec.service_name for spec in service_env._SPECS}
    assert {"testgen", "entropy-data", "marmot", "evidently", "odd-platform"} <= names
