"""Typed parsing of ``tofu output -json secrets``.

:class:`NexusConfig` is the canonical representation of the
SECRETS_JSON payload produced by the OpenTofu stack. It is built from
either a raw JSON string (:meth:`NexusConfig.from_secrets_json`) or
directly from the tofu CLI (:meth:`NexusConfig.from_tofu_output`), and
is the single source of truth for the secret schema consumed by the
rest of ``nexus_deploy``.

Field-mapping ground truth: every entry in ``_FIELDS`` is one
``(bash_var, json_key, fallback)`` tuple. Adding a new secret means
editing ``_FIELDS`` here AND adding the matching tofu variable.

Out of scope (these are read elsewhere):
- ``DOMAIN`` / ``ADMIN_EMAIL`` — read from ``config.tfvars`` via
  :mod:`nexus_deploy.tfvars`, not from ``tofu output secrets``.
- ``CF_ACCESS_CLIENT_ID`` / ``CF_ACCESS_CLIENT_SECRET`` — read from
  the separate ``tofu output ssh_service_token``.
- ``IMAGE_VERSIONS_JSON`` — separate ``tofu output image_versions``.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, ValidationError


class ConfigError(Exception):
    """Raised when SECRETS_JSON parsing fails (malformed JSON, schema mismatch)."""


# ---------------------------------------------------------------------------
# Field schema — single source of truth.
#
# Each tuple: (bash_var_name, json_key, fallback_when_missing).
#
# `bash_var_name` is what `dump_shell()` emits for downstream shell
# consumers via `eval`. `json_key` is the snake_case key from
# `tofu output -json secrets`. `fallback` is the value substituted when
# the JSON key is absent or empty:
#   - "" is the overwhelming majority (omit-if-empty)
#   - DEFAULT_ADMIN_USERNAME is the admin_username default
#   - "External Storage" / "auto" are explicit non-empty defaults
# ---------------------------------------------------------------------------

#: Fallback admin username, kept identical to `variable "admin_username"` in
#: tofu/stack/variables.tf. It used to read "admin" here while Terraform said
#: "nexus", so a deploy that lost the tofu output silently handed back exactly
#: the name CLAUDE.md's `nexus-` rule exists to prevent (#780). Every Python
#: site that needs a fallback imports this one rather than repeating a literal.
DEFAULT_ADMIN_USERNAME = "nexus"

_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("ADMIN_USERNAME", "admin_username", DEFAULT_ADMIN_USERNAME),
    ("INFISICAL_PASS", "infisical_admin_password", ""),
    ("INFISICAL_ENCRYPTION_KEY", "infisical_encryption_key", ""),
    ("INFISICAL_AUTH_SECRET", "infisical_auth_secret", ""),
    ("INFISICAL_DB_PASSWORD", "infisical_db_password", ""),
    ("PORTAINER_PASS", "portainer_admin_password", ""),
    ("KUMA_PASS", "kuma_admin_password", ""),
    ("GRAFANA_PASS", "grafana_admin_password", ""),
    ("DAGSTER_DB_PASS", "dagster_db_password", ""),
    ("KESTRA_PASS", "kestra_admin_password", ""),
    ("KESTRA_DB_PASS", "kestra_db_password", ""),
    ("N8N_PASS", "n8n_admin_password", ""),
    ("METABASE_PASS", "metabase_admin_password", ""),
    ("SUPERSET_PASS", "superset_admin_password", ""),
    ("SUPERSET_DB_PASS", "superset_db_password", ""),
    ("SUPERSET_SECRET", "superset_secret_key", ""),
    ("CLOUDBEAVER_PASS", "cloudbeaver_admin_password", ""),
    ("MEILISEARCH_MASTER_KEY", "meilisearch_master_key", ""),
    ("HEDGEDOC_SESSION_SECRET", "hedgedoc_session_secret", ""),
    ("HEDGEDOC_DB_PASS", "hedgedoc_db_password", ""),
    ("HEDGEDOC_ADMIN_PASS", "hedgedoc_admin_password", ""),
    ("LITELLM_MASTER_KEY", "litellm_master_key", ""),
    ("LITELLM_SALT_KEY", "litellm_salt_key", ""),
    ("LITELLM_DB_PASS", "litellm_db_password", ""),
    ("LAKEKEEPER_DB_PASS", "lakekeeper_db_password", ""),
    ("MLFLOW_DB_PASS", "mlflow_db_password", ""),
    ("CUBE_API_SECRET", "cube_api_secret", ""),
    ("DATACONTRACT_API_KEY", "datacontract_api_key", ""),
    ("DUCKDB_QUACK_TOKEN", "duckdb_quack_token", ""),
    ("APICURIO_DB_PASS", "apicurio_db_password", ""),
    ("CASSANDRA_ADMIN_PASS", "cassandra_admin_password", ""),
    ("HIVE_DB_PASS", "hive_db_password", ""),
    ("MINDSDB_PASS", "mindsdb_password", ""),
    ("MINDSDB_DB_PASS", "mindsdb_db_password", ""),
    ("HUE_SECRET_KEY", "hue_secret_key", ""),
    ("HUE_ADMIN_PASS", "hue_admin_password", ""),
    ("HUE_DB_PASS", "hue_db_password", ""),
    ("KEYCLOAK_DB_PASS", "keycloak_db_password", ""),
    ("LANGFUSE_DB_PASS", "langfuse_db_password", ""),
    ("LANGFUSE_CLICKHOUSE_PASS", "langfuse_clickhouse_password", ""),
    ("LANGFUSE_REDIS_PASS", "langfuse_redis_password", ""),
    ("LANGFUSE_NEXTAUTH_SECRET", "langfuse_nextauth_secret", ""),
    ("LANGFUSE_SALT", "langfuse_salt", ""),
    ("LANGFUSE_ENCRYPTION_KEY", "langfuse_encryption_key", ""),
    ("LANGFUSE_ADMIN_PASS", "langfuse_admin_password", ""),
    ("LANGFUSE_PUBLIC_KEY", "langfuse_public_key", ""),
    ("LANGFUSE_SECRET_KEY", "langfuse_secret_key", ""),
    ("KEYCLOAK_ADMIN_PASS", "keycloak_admin_password", ""),
    ("KEYCLOAK_BOOTSTRAP_PASS", "keycloak_bootstrap_password", ""),
    ("AIRFLOW_ADMIN_PASS", "airflow_admin_password", ""),
    ("AIRFLOW_DB_PASS", "airflow_db_password", ""),
    ("AIRFLOW_JWT_SECRET", "airflow_jwt_secret", ""),
    ("AIRFLOW_API_SECRET_KEY", "airflow_api_secret_key", ""),
    ("AIRFLOW_FERNET_KEY", "airflow_fernet_key", ""),
    ("UNITY_CATALOG_DB_PASS", "unity_catalog_db_password", ""),
    ("QDRANT_API_KEY", "qdrant_api_key", ""),
    ("LANGFLOW_SUPERUSER_PASS", "langflow_superuser_password", ""),
    ("LANGFLOW_SECRET_KEY", "langflow_secret_key", ""),
    ("LABEL_STUDIO_ADMIN_PASS", "label_studio_admin_password", ""),
    ("LABEL_STUDIO_USER_TOKEN", "label_studio_user_token", ""),
    ("MEMGRAPH_PASS", "memgraph_password", ""),
    ("OPEN_WEBUI_ADMIN_PASS", "open_webui_admin_password", ""),
    ("OPEN_WEBUI_SECRET_KEY", "open_webui_secret_key", ""),
    ("FLOWISE_ADMIN_PASS", "flowise_admin_password", ""),
    ("FLOWISE_DB_PASS", "flowise_db_password", ""),
    ("OPEN_NOTEBOOK_PASS", "open_notebook_password", ""),
    ("OPEN_NOTEBOOK_ENCRYPTION_KEY", "open_notebook_encryption_key", ""),
    ("OPEN_NOTEBOOK_DB_PASS", "open_notebook_db_password", ""),
    ("NIFI_PASS", "nifi_password", ""),
    ("NIFI_SENSITIVE_PROPS_KEY", "nifi_sensitive_props_key", ""),
    ("STARROCKS_ROOT_PASS", "starrocks_root_password", ""),
    ("BYTEBASE_DB_PASS", "bytebase_db_password", ""),
    ("BYTEBASE_ADMIN_PASS", "bytebase_admin_password", ""),
    ("HASURA_DB_PASS", "hasura_db_password", ""),
    ("HASURA_ADMIN_SECRET", "hasura_admin_secret", ""),
    ("VALKEY_PASS", "valkey_password", ""),
    ("PARADEDB_PASS", "paradedb_password", ""),
    ("DOCLING_API_KEY", "docling_api_key", ""),
    ("LIGHTDASH_DB_PASS", "lightdash_db_password", ""),
    ("LIGHTDASH_SECRET", "lightdash_secret", ""),
    ("LIGHTDASH_S3_PASS", "lightdash_s3_password", ""),
    ("LIGHTDASH_ADMIN_PASS", "lightdash_admin_password", ""),
    ("RAY_AUTH_TOKEN", "ray_auth_token", ""),
    ("MATHESAR_DB_PASS", "mathesar_db_password", ""),
    ("MATHESAR_SECRET_KEY", "mathesar_secret_key", ""),
    ("MATHESAR_ADMIN_PASS", "mathesar_admin_password", ""),
    ("DREMIO_ADMIN_PASS", "dremio_admin_password", ""),
    ("ANYTHINGLLM_PASS", "anythingllm_password", ""),
    ("ANYTHINGLLM_JWT_SECRET", "anythingllm_jwt_secret", ""),
    ("MSSQL_SA_PASS", "mssql_sa_password", ""),
    ("MSSQL_PASS", "mssql_password", ""),
    ("CONDUIT_API_TOKEN", "conduit_api_token", ""),
    ("RABBITMQ_PASS", "rabbitmq_password", ""),
    ("MOSQUITTO_PASS", "mosquitto_password", ""),
    ("NODE_RED_ADMIN_PASS", "node_red_admin_password", ""),
    ("NODE_RED_CREDENTIAL_SECRET", "node_red_credential_secret", ""),
    ("MYSQL_ROOT_PASS", "mysql_root_password", ""),
    ("MYSQL_PASS", "mysql_password", ""),
    ("RSTUDIO_PASS", "rstudio_password", ""),
    ("NATS_PASS", "nats_password", ""),
    ("OPENBAO_UNSEAL_KEY", "openbao_unseal_key", ""),
    ("OPENBAO_ADMIN_PASS", "openbao_admin_password", ""),
    ("JENA_FUSEKI_ADMIN_PASS", "jena_fuseki_admin_password", ""),
    ("ZEPPELIN_ADMIN_PASS", "zeppelin_admin_password", ""),
    ("SEARXNG_SECRET", "searxng_secret", ""),
    ("SURREALDB_PASS", "surrealdb_password", ""),
    ("BOOKSTACK_APP_KEY", "bookstack_app_key", ""),
    ("BOOKSTACK_DB_PASS", "bookstack_db_password", ""),
    ("BOOKSTACK_DB_ROOT_PASS", "bookstack_db_root_password", ""),
    ("BOOKSTACK_ADMIN_PASS", "bookstack_admin_password", ""),
    ("DRAGONFLY_PASS", "dragonfly_password", ""),
    ("ORACLE_PASS", "oracle_password", ""),
    ("ORACLE_SYSTEM_PASS", "oracle_system_password", ""),
    ("ARCADEDB_PASS", "arcadedb_password", ""),
    ("ARCADEDB_ROOT_PASS", "arcadedb_root_password", ""),
    ("MILVUS_PASS", "milvus_password", ""),
    ("MILVUS_ROOT_PASS", "milvus_root_password", ""),
    ("FLUSS_PASS", "fluss_password", ""),
    ("PINOT_PASS", "pinot_password", ""),
    ("DRUID_ADMIN_PASS", "druid_admin_password", ""),
    ("DRUID_SYSTEM_PASS", "druid_system_password", ""),
    ("DRUID_DB_PASS", "druid_db_password", ""),
    ("DATAHUB_ADMIN_PASS", "datahub_admin_password", ""),
    ("DATAHUB_DB_PASS", "datahub_db_password", ""),
    ("DATAHUB_SECRET", "datahub_secret", ""),
    ("DATAHUB_SYSTEM_CLIENT_SECRET", "datahub_system_client_secret", ""),
    ("DATAHUB_TOKEN_SIGNING_KEY", "datahub_token_signing_key", ""),
    ("DATAHUB_TOKEN_SALT", "datahub_token_salt", ""),
    ("DATAHUB_ENCRYPTION_KEY", "datahub_encryption_key", ""),
    ("BASEROW_ADMIN_PASS", "baserow_admin_password", ""),
    ("DIRECTUS_SECRET", "directus_secret", ""),
    ("DIRECTUS_ADMIN_PASS", "directus_admin_password", ""),
    ("DIRECTUS_DB_PASS", "directus_db_password", ""),
    ("GRIST_SESSION_SECRET", "grist_session_secret", ""),
    ("PHOENIX_SECRET", "phoenix_secret", ""),
    ("PHOENIX_ADMIN_PASS", "phoenix_admin_password", ""),
    ("ZENML_ADMIN_PASS", "zenml_admin_password", ""),
    ("ZENML_JWT_SECRET", "zenml_jwt_secret", ""),
    ("ZENML_ENCRYPTION_KEY", "zenml_encryption_key", ""),
    ("TESTGEN_PASS", "testgen_password", ""),
    ("TESTGEN_DECRYPT_SALT", "testgen_decrypt_salt", ""),
    ("TESTGEN_DECRYPT_PASS", "testgen_decrypt_password", ""),
    ("TESTGEN_JWT_KEY", "testgen_jwt_key", ""),
    ("TESTGEN_DB_PASS", "testgen_db_password", ""),
    ("ENTROPY_DATA_DB_PASS", "entropy_data_db_password", ""),
    ("MARMOT_ADMIN_PASS", "marmot_admin_password", ""),
    ("MARMOT_DB_PASS", "marmot_db_password", ""),
    ("MARMOT_ENCRYPTION_KEY", "marmot_encryption_key", ""),
    ("EVIDENTLY_SECRET", "evidently_secret", ""),
    ("ODD_PLATFORM_PASS", "odd_platform_password", ""),
    ("ODD_PLATFORM_DB_PASS", "odd_platform_db_password", ""),
    ("QUESTDB_PG_PASS", "questdb_pg_password", ""),
    ("INFLUXDB_ADMIN_PASSWORD", "influxdb_admin_password", ""),
    ("INFLUXDB_ADMIN_TOKEN", "influxdb_admin_token", ""),
    ("NEO4J_ADMIN_PASSWORD", "neo4j_admin_password", ""),
    ("NUSSKNACKER_ADMIN_PASSWORD", "nussknacker_admin_password", ""),
    ("MONGODB_ROOT_PASSWORD", "mongodb_root_password", ""),
    ("MONGODB_EXPRESS_SESSION_SECRET", "mongodb_express_session_secret", ""),
    ("TEMPORAL_DB_PASS", "temporal_db_password", ""),
    ("OPENSEARCH_ADMIN_PASS", "opensearch_admin_password", ""),
    ("MARQUEZ_DB_PASS", "marquez_db_password", ""),
    ("MARQUEZ_OPENSEARCH_PASS", "marquez_opensearch_password", ""),
    ("PLANKA_SECRET_KEY", "planka_secret_key", ""),
    ("PLANKA_DB_PASS", "planka_db_password", ""),
    ("PLANKA_ADMIN_PASS", "planka_admin_password", ""),
    ("POSTGREST_JWT_SECRET", "postgrest_jwt_secret", ""),
    ("MAGE_PASS", "mage_admin_password", ""),
    ("SFTPGO_ADMIN_PASS", "sftpgo_admin_password", ""),
    ("SFTPGO_USER_PASS", "sftpgo_user_password", ""),
    ("HOPPSCOTCH_DB_PASS", "hoppscotch_db_password", ""),
    ("HOPPSCOTCH_JWT", "hoppscotch_jwt_secret", ""),
    ("HOPPSCOTCH_SESSION", "hoppscotch_session_secret", ""),
    ("HOPPSCOTCH_ENCRYPTION", "hoppscotch_encryption_key", ""),
    ("MELTANO_DB_PASS", "meltano_db_password", ""),
    ("SODA_DB_PASS", "soda_db_password", ""),
    ("EVIDENCE_DB_PASS", "evidence_db_password", ""),
    ("REDPANDA_ADMIN_PASS", "redpanda_admin_password", ""),
    ("POSTGRES_PASS", "postgres_password", ""),
    ("PG_DUCKLAKE_PASS", "pgducklake_password", ""),
    ("HETZNER_S3_BUCKET_PGDUCKLAKE", "hetzner_s3_bucket_pgducklake", ""),
    ("TIMESCALEDB_PASS", "timescaledb_password", ""),
    ("PGADMIN_PASS", "pgadmin_password", ""),
    ("PREFECT_DB_PASS", "prefect_db_password", ""),
    ("RUSTFS_ROOT_PASS", "rustfs_root_password", ""),
    ("SEAWEEDFS_ADMIN_PASS", "seaweedfs_admin_password", ""),
    ("GARAGE_ADMIN_TOKEN", "garage_admin_token", ""),
    ("GARAGE_RPC_SECRET", "garage_rpc_secret", ""),
    ("LAKEFS_DB_PASS", "lakefs_db_password", ""),
    ("LAKEFS_ENCRYPT_SECRET", "lakefs_encrypt_secret", ""),
    ("LAKEFS_ADMIN_ACCESS_KEY", "lakefs_admin_access_key", ""),
    ("LAKEFS_ADMIN_SECRET_KEY", "lakefs_admin_secret_key", ""),
    ("HETZNER_S3_SERVER", "hetzner_s3_server", ""),
    ("HETZNER_S3_REGION", "hetzner_s3_region", ""),
    ("HETZNER_S3_ACCESS_KEY", "hetzner_s3_access_key", ""),
    ("HETZNER_S3_SECRET_KEY", "hetzner_s3_secret_key", ""),
    ("HETZNER_S3_BUCKET", "hetzner_s3_bucket_lakefs", ""),
    ("HETZNER_S3_BUCKET_GENERAL", "hetzner_s3_bucket_general", ""),
    ("EXTERNAL_S3_ENDPOINT", "external_s3_endpoint", ""),
    ("EXTERNAL_S3_REGION", "external_s3_region", "auto"),
    ("EXTERNAL_S3_ACCESS_KEY", "external_s3_access_key", ""),
    ("EXTERNAL_S3_SECRET_KEY", "external_s3_secret_key", ""),
    ("EXTERNAL_S3_BUCKET", "external_s3_bucket", ""),
    ("EXTERNAL_S3_LABEL", "external_s3_label", "External Storage"),
    ("R2_DATA_ENDPOINT", "r2_data_endpoint", ""),
    ("R2_DATA_ACCESS_KEY", "r2_data_access_key", ""),
    ("R2_DATA_SECRET_KEY", "r2_data_secret_key", ""),
    ("R2_DATA_BUCKET", "r2_data_bucket", ""),
    ("FILESTASH_ADMIN_PASSWORD", "filestash_admin_password", ""),
    ("WINDMILL_ADMIN_PASS", "windmill_admin_password", ""),
    ("WINDMILL_DB_PASS", "windmill_db_password", ""),
    ("WINDMILL_SUPERADMIN_SECRET", "windmill_superadmin_secret", ""),
    ("OPENMETADATA_ADMIN_PASS", "openmetadata_admin_password", ""),
    ("OPENMETADATA_DB_PASS", "openmetadata_db_password", ""),
    ("OPENMETADATA_AIRFLOW_PASS", "openmetadata_airflow_password", ""),
    ("OPENMETADATA_FERNET_KEY", "openmetadata_fernet_key", ""),
    ("GITEA_ADMIN_PASS", "gitea_admin_password", ""),
    ("GITEA_USER_PASS", "gitea_user_password", ""),
    ("GITEA_DB_PASS", "gitea_db_password", ""),
    ("FORGEJO_ADMIN_PASS", "forgejo_admin_password", ""),
    ("FORGEJO_USER_PASS", "forgejo_user_password", ""),
    ("FORGEJO_DB_PASS", "forgejo_db_password", ""),
    ("FORGEJO_RUNNER_SECRET", "forgejo_runner_secret", ""),
    ("FORGEJO_SERVICE_TOKEN_ID", "forgejo_service_token_id", ""),
    ("FORGEJO_SERVICE_TOKEN_SECRET", "forgejo_service_token_secret", ""),
    ("CLICKHOUSE_ADMIN_PASS", "clickhouse_admin_password", ""),
    ("WIKIJS_ADMIN_PASS", "wikijs_admin_password", ""),
    ("WIKIJS_DB_PASS", "wikijs_db_password", ""),
    ("WOODPECKER_AGENT_SECRET", "woodpecker_agent_secret", ""),
    ("NOCODB_ADMIN_PASS", "nocodb_admin_password", ""),
    ("BUDIBASE_ADMIN_PASS", "budibase_admin_password", ""),
    ("NOCODB_DB_PASS", "nocodb_db_password", ""),
    ("NOCODB_JWT_SECRET", "nocodb_jwt_secret", ""),
    ("DINKY_ADMIN_PASS", "dinky_admin_password", ""),
    ("APPSMITH_ENCRYPTION_PASSWORD", "appsmith_encryption_password", ""),
    ("APPSMITH_ENCRYPTION_SALT", "appsmith_encryption_salt", ""),
    ("DIFY_ADMIN_PASS", "dify_admin_password", ""),
    ("DIFY_DB_PASS", "dify_db_password", ""),
    ("DIFY_REDIS_PASS", "dify_redis_password", ""),
    ("DIFY_SECRET_KEY", "dify_secret_key", ""),
    ("DIFY_WEAVIATE_API_KEY", "dify_weaviate_api_key", ""),
    ("DIFY_SANDBOX_API_KEY", "dify_sandbox_api_key", ""),
    ("DIFY_PLUGIN_DAEMON_KEY", "dify_plugin_daemon_key", ""),
    ("DIFY_PLUGIN_INNER_API_KEY", "dify_plugin_inner_api_key", ""),
    ("DOCKERHUB_USER", "dockerhub_username", ""),
    ("DOCKERHUB_TOKEN", "dockerhub_token", ""),
)


class NexusConfig(BaseModel):
    """Typed view of ``tofu output -json secrets``.

    All fields are ``str | None`` to mirror jq's ``// empty`` semantics:
    a missing or null JSON value parses as ``None`` and renders as the
    empty string in :meth:`dump_shell`. Per-field fallbacks (admin
    username, the two ``EXTERNAL_S3_*`` overwrites) are applied at
    :meth:`dump_shell` time, not at parse time, so the round-trip
    (parse → dump → re-parse) is lossless for actual JSON inputs.

    ``frozen=True`` because a config is constructed once per deploy and
    must not mutate; ``extra="ignore"`` so adding a new tofu output key
    doesn't break parsing for unrelated callers (additive evolution).
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    admin_username: str | None = None
    infisical_admin_password: str | None = None
    infisical_encryption_key: str | None = None
    infisical_auth_secret: str | None = None
    infisical_db_password: str | None = None
    portainer_admin_password: str | None = None
    kuma_admin_password: str | None = None
    grafana_admin_password: str | None = None
    dagster_db_password: str | None = None
    kestra_admin_password: str | None = None
    kestra_db_password: str | None = None
    n8n_admin_password: str | None = None
    metabase_admin_password: str | None = None
    superset_admin_password: str | None = None
    superset_db_password: str | None = None
    superset_secret_key: str | None = None
    cloudbeaver_admin_password: str | None = None
    meilisearch_master_key: str | None = None
    hedgedoc_session_secret: str | None = None
    hedgedoc_db_password: str | None = None
    hedgedoc_admin_password: str | None = None
    litellm_master_key: str | None = None
    litellm_salt_key: str | None = None
    litellm_db_password: str | None = None
    lakekeeper_db_password: str | None = None
    mlflow_db_password: str | None = None
    cube_api_secret: str | None = None
    datacontract_api_key: str | None = None
    duckdb_quack_token: str | None = None
    apicurio_db_password: str | None = None
    cassandra_admin_password: str | None = None
    hive_db_password: str | None = None
    mindsdb_password: str | None = None
    mindsdb_db_password: str | None = None
    hue_secret_key: str | None = None
    hue_admin_password: str | None = None
    hue_db_password: str | None = None
    keycloak_db_password: str | None = None
    langfuse_db_password: str | None = None
    langfuse_clickhouse_password: str | None = None
    langfuse_redis_password: str | None = None
    langfuse_nextauth_secret: str | None = None
    langfuse_salt: str | None = None
    langfuse_encryption_key: str | None = None
    langfuse_admin_password: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    keycloak_admin_password: str | None = None
    keycloak_bootstrap_password: str | None = None
    airflow_admin_password: str | None = None
    airflow_db_password: str | None = None
    airflow_jwt_secret: str | None = None
    airflow_api_secret_key: str | None = None
    airflow_fernet_key: str | None = None
    unity_catalog_db_password: str | None = None
    qdrant_api_key: str | None = None
    langflow_superuser_password: str | None = None
    langflow_secret_key: str | None = None
    label_studio_admin_password: str | None = None
    label_studio_user_token: str | None = None
    memgraph_password: str | None = None
    open_webui_admin_password: str | None = None
    open_webui_secret_key: str | None = None
    flowise_admin_password: str | None = None
    flowise_db_password: str | None = None
    open_notebook_password: str | None = None
    open_notebook_encryption_key: str | None = None
    open_notebook_db_password: str | None = None
    nifi_password: str | None = None
    nifi_sensitive_props_key: str | None = None
    starrocks_root_password: str | None = None
    bytebase_db_password: str | None = None
    bytebase_admin_password: str | None = None
    hasura_db_password: str | None = None
    hasura_admin_secret: str | None = None
    valkey_password: str | None = None
    paradedb_password: str | None = None
    docling_api_key: str | None = None
    lightdash_db_password: str | None = None
    lightdash_secret: str | None = None
    lightdash_s3_password: str | None = None
    lightdash_admin_password: str | None = None
    ray_auth_token: str | None = None
    mathesar_db_password: str | None = None
    mathesar_secret_key: str | None = None
    mathesar_admin_password: str | None = None
    dremio_admin_password: str | None = None
    anythingllm_password: str | None = None
    anythingllm_jwt_secret: str | None = None
    mssql_sa_password: str | None = None
    mssql_password: str | None = None
    conduit_api_token: str | None = None
    rabbitmq_password: str | None = None
    mosquitto_password: str | None = None
    node_red_admin_password: str | None = None
    node_red_credential_secret: str | None = None
    mysql_root_password: str | None = None
    mysql_password: str | None = None
    rstudio_password: str | None = None
    nats_password: str | None = None
    openbao_unseal_key: str | None = None
    openbao_admin_password: str | None = None
    jena_fuseki_admin_password: str | None = None
    zeppelin_admin_password: str | None = None
    searxng_secret: str | None = None
    surrealdb_password: str | None = None
    bookstack_app_key: str | None = None
    bookstack_db_password: str | None = None
    bookstack_db_root_password: str | None = None
    bookstack_admin_password: str | None = None
    dragonfly_password: str | None = None
    oracle_password: str | None = None
    oracle_system_password: str | None = None
    arcadedb_password: str | None = None
    arcadedb_root_password: str | None = None
    milvus_password: str | None = None
    milvus_root_password: str | None = None
    fluss_password: str | None = None
    pinot_password: str | None = None
    druid_admin_password: str | None = None
    druid_system_password: str | None = None
    druid_db_password: str | None = None
    datahub_admin_password: str | None = None
    datahub_db_password: str | None = None
    datahub_secret: str | None = None
    datahub_system_client_secret: str | None = None
    datahub_token_signing_key: str | None = None
    datahub_token_salt: str | None = None
    datahub_encryption_key: str | None = None
    baserow_admin_password: str | None = None
    directus_secret: str | None = None
    directus_admin_password: str | None = None
    directus_db_password: str | None = None
    grist_session_secret: str | None = None
    phoenix_secret: str | None = None
    phoenix_admin_password: str | None = None
    zenml_admin_password: str | None = None
    zenml_jwt_secret: str | None = None
    zenml_encryption_key: str | None = None
    testgen_password: str | None = None
    testgen_decrypt_salt: str | None = None
    testgen_decrypt_password: str | None = None
    testgen_jwt_key: str | None = None
    testgen_db_password: str | None = None
    entropy_data_db_password: str | None = None
    marmot_admin_password: str | None = None
    marmot_db_password: str | None = None
    marmot_encryption_key: str | None = None
    evidently_secret: str | None = None
    odd_platform_password: str | None = None
    odd_platform_db_password: str | None = None
    questdb_pg_password: str | None = None
    influxdb_admin_password: str | None = None
    influxdb_admin_token: str | None = None
    neo4j_admin_password: str | None = None
    nussknacker_admin_password: str | None = None
    mongodb_root_password: str | None = None
    mongodb_express_session_secret: str | None = None
    temporal_db_password: str | None = None
    opensearch_admin_password: str | None = None
    marquez_db_password: str | None = None
    marquez_opensearch_password: str | None = None
    planka_secret_key: str | None = None
    planka_db_password: str | None = None
    planka_admin_password: str | None = None
    postgrest_jwt_secret: str | None = None
    mage_admin_password: str | None = None
    sftpgo_admin_password: str | None = None
    sftpgo_user_password: str | None = None
    hoppscotch_db_password: str | None = None
    hoppscotch_jwt_secret: str | None = None
    hoppscotch_session_secret: str | None = None
    hoppscotch_encryption_key: str | None = None
    meltano_db_password: str | None = None
    soda_db_password: str | None = None
    evidence_db_password: str | None = None
    redpanda_admin_password: str | None = None
    postgres_password: str | None = None
    pgducklake_password: str | None = None
    hetzner_s3_bucket_pgducklake: str | None = None
    timescaledb_password: str | None = None
    pgadmin_password: str | None = None
    prefect_db_password: str | None = None
    rustfs_root_password: str | None = None
    seaweedfs_admin_password: str | None = None
    garage_admin_token: str | None = None
    garage_rpc_secret: str | None = None
    lakefs_db_password: str | None = None
    lakefs_encrypt_secret: str | None = None
    lakefs_admin_access_key: str | None = None
    lakefs_admin_secret_key: str | None = None
    hetzner_s3_server: str | None = None
    hetzner_s3_region: str | None = None
    hetzner_s3_access_key: str | None = None
    hetzner_s3_secret_key: str | None = None
    hetzner_s3_bucket_lakefs: str | None = None
    hetzner_s3_bucket_general: str | None = None
    external_s3_endpoint: str | None = None
    external_s3_region: str | None = None
    external_s3_access_key: str | None = None
    external_s3_secret_key: str | None = None
    external_s3_bucket: str | None = None
    external_s3_label: str | None = None
    r2_data_endpoint: str | None = None
    r2_data_access_key: str | None = None
    r2_data_secret_key: str | None = None
    r2_data_bucket: str | None = None
    filestash_admin_password: str | None = None
    windmill_admin_password: str | None = None
    windmill_db_password: str | None = None
    windmill_superadmin_secret: str | None = None
    openmetadata_admin_password: str | None = None
    openmetadata_db_password: str | None = None
    openmetadata_airflow_password: str | None = None
    openmetadata_fernet_key: str | None = None
    gitea_admin_password: str | None = None
    gitea_user_password: str | None = None
    gitea_db_password: str | None = None
    forgejo_admin_password: str | None = None
    forgejo_user_password: str | None = None
    forgejo_db_password: str | None = None
    forgejo_runner_secret: str | None = None
    forgejo_service_token_id: str | None = None
    forgejo_service_token_secret: str | None = None
    clickhouse_admin_password: str | None = None
    wikijs_admin_password: str | None = None
    wikijs_db_password: str | None = None
    woodpecker_agent_secret: str | None = None
    nocodb_admin_password: str | None = None
    budibase_admin_password: str | None = None
    nocodb_db_password: str | None = None
    nocodb_jwt_secret: str | None = None
    dinky_admin_password: str | None = None
    appsmith_encryption_password: str | None = None
    appsmith_encryption_salt: str | None = None
    dify_admin_password: str | None = None
    dify_db_password: str | None = None
    dify_redis_password: str | None = None
    dify_secret_key: str | None = None
    dify_weaviate_api_key: str | None = None
    dify_sandbox_api_key: str | None = None
    dify_plugin_daemon_key: str | None = None
    dify_plugin_inner_api_key: str | None = None
    dockerhub_username: str | None = None
    dockerhub_token: str | None = None

    # Schema is exposed for tests + tooling so they don't re-derive it.
    FIELDS: ClassVar[tuple[tuple[str, str, str], ...]] = _FIELDS

    @classmethod
    def from_secrets_json(cls, raw: str) -> NexusConfig:
        """Parse the output of ``tofu output -json secrets``.

        ``raw`` may be the literal string ``"{}"`` (the fallback when
        tofu state is missing), in which case every field is ``None``
        and :meth:`dump_shell` emits the per-field defaults from
        ``_FIELDS``.
        """
        # ConfigError messages do NOT include the underlying exception's
        # `str(exc)` even though Python lets us. pydantic ValidationError's
        # default repr embeds the offending input values, and
        # JSONDecodeError can include a snippet of the raw input near the
        # parse failure — both can carry secret bytes from SECRETS_JSON.
        # The original exception is still available via `__cause__` when
        # operators reproduce locally with a debugger; the printed CLI
        # error stays free of raw input.
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConfigError("SECRETS_JSON is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ConfigError(f"SECRETS_JSON must be a JSON object, got {type(payload).__name__}")
        try:
            return cls.model_validate(payload)
        except ValidationError as exc:  # pragma: no cover — every field is Optional[str]
            # Reachable only if a future field gains stricter validation.
            raise ConfigError("SECRETS_JSON failed validation") from exc

    @classmethod
    def from_tofu_output(cls, tofu_dir: Path = Path("tofu/stack")) -> NexusConfig:
        """Run ``tofu output -json secrets`` in ``tofu_dir`` and parse.

        Includes the "tofu failed → treat as empty config" fallback so
        callers can rely on a usable :class:`NexusConfig` even when the
        tofu state is missing or the CLI is unavailable.
        """
        try:
            completed = subprocess.run(
                ["tofu", "output", "-json", "secrets"],
                cwd=tofu_dir,
                check=True,
                capture_output=True,
                text=True,
            )
        except (FileNotFoundError, subprocess.CalledProcessError):
            return cls.from_secrets_json("{}")
        return cls.from_secrets_json(completed.stdout)

    def dump_shell(self) -> str:
        """Render bash assignments for ``eval``-style consumption.

        Each entry in :data:`_FIELDS` becomes a ``VAR=value`` line in
        source order (not alphabetical), so reviewers can scan the
        block top-to-bottom alongside the schema definition. Values
        are passed through :func:`shlex.quote` because the emitted
        block is consumed via ``eval``; without quoting, an embedded
        ``$``, backtick, or ``;`` in a secret value would trigger
        command substitution / variable expansion / command
        termination at eval time.
        """
        lines: list[str] = []
        for bash_var, json_key, fallback in _FIELDS:
            value = getattr(self, json_key)
            if value is None or value == "":
                value = fallback
            lines.append(f"{bash_var}={shlex.quote(value)}")
        return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Service hostname composition (Issue #540)
# ---------------------------------------------------------------------------


def service_host(prefix: str, domain: str, separator: str = ".") -> str:
    """Compose a service hostname under the configured subdomain separator.

    Standard single-tenant installs use ``separator='.'`` and produce
    the dot form ``<prefix>.<domain>``. Multi-tenant forks (e.g. an
    education / classroom admin panel built on top of Nexus-Stack)
    provision tenants under a shared base domain via flat subdomains:
    setting ``separator='-'`` on a tenant
    whose ``DOMAIN`` is ``user1.example.com`` produces
    ``<prefix>-user1.example.com`` — which matches the DNS records
    Tofu provisions for that tenant.

    Examples::

        service_host("kestra", "example.com")            # → "kestra.example.com"
        service_host("kestra", "user1.example.com", "-") # → "kestra-user1.example.com"
        service_host("ssh",    "example.com")            # → "ssh.example.com"

    Empty / falsy ``domain`` returns just ``prefix`` (the caller is
    expected to guard against this — every legitimate caller has a
    domain by the time service URLs are built).
    """
    if not domain:
        return prefix
    return f"{prefix}{separator}{domain}"
