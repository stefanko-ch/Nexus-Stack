# =============================================================================
# Locals
# =============================================================================

locals {
  # Resource prefix derived from domain (e.g., "example.com" → "nexus-example-com")
  # This ensures unique resource names when multiple users deploy Nexus-Stack
  resource_prefix = "nexus-${replace(var.domain, ".", "-")}"

  # List of emails allowed to access services (admin + optional user + optional guests)
  # user_email and guest_emails may be comma-separated, so split and trim into individual entries
  allowed_emails = distinct(compact(concat(
    [trimspace(var.admin_email)],
    [for email in split(",", var.user_email) : trimspace(email)],
    [for email in split(",", var.guest_emails) : trimspace(email)]
  )))

  # First-boot lines that tell a release gate server which directory of the
  # backup bucket is its own (#1049). From the first boot on, so that a
  # teardown knows it even when the deploy never got as far as recording it.
  # Empty for every other server. s3_persistence.STORAGE_AREA_FILE names the
  # same path.
  record_storage_area = var.storage_area == "" ? "" : join("\n", [
    "",
    "mkdir -p /mnt/nexus-data",
    "echo '${var.storage_area}' > /mnt/nexus-data/.nexus-storage-area",
  ])
}

# =============================================================================
# SSH Key
# =============================================================================

resource "hcloud_ssh_key" "main" {
  name       = "${local.resource_prefix}-key"
  public_key = trimspace(file(var.ssh_public_key_path))
}

# =============================================================================
# Generated Secrets
# =============================================================================

# Infisical secrets
resource "random_password" "infisical_admin" {
  length  = 24
  special = false
}

resource "random_password" "infisical_encryption_key" {
  length  = 32
  special = false
}

resource "random_password" "infisical_auth_secret" {
  length  = 32
  special = false
}

resource "random_password" "infisical_db_password" {
  length  = 24
  special = false
}

# Portainer admin password (for future use)
resource "random_password" "portainer_admin" {
  length  = 24
  special = false
}

# Uptime Kuma admin password
resource "random_password" "kuma_admin" {
  length  = 24
  special = false
}

# Grafana admin password
resource "random_password" "grafana_admin" {
  length  = 24
  special = false
}

# Dagster database password
resource "random_password" "dagster_db" {
  length  = 24
  special = false
}

# Kestra admin password.
#
# Kestra v1.0 OSS basic-auth has a hard validator: the password MUST
# contain at least one uppercase, one lowercase, AND one digit. If any
# of the three is missing, Kestra silently *disables* basic-auth — all
# /api/v1/* calls return 401, /api/v1/configs shows
# `basicAuthEnabled: null`, and `/api/v1/basicAuthValidationErrors`
# spits out the exact rule. With `special = false` and no character-
# class minima, `random_password` produced an alphabetic-only string
# (no digit) and broke every Kestra sync-flow registration in
# deploy.sh on that spin-up.
#
# `min_numeric/upper/lower = 1` enforces Kestra's rule on every
# regenerated password.
#
# Survives a rebuild teardown: teardown.yml destroys with
# `-exclude=random_password.kestra_admin`, because browsers keep the
# remembered Kestra login and a new password meant 401 for every user
# after every teardown (#942). Renaming this resource breaks that
# exclusion; tests/unit/test_kestra_password_lifecycle.py pins both.
resource "random_password" "kestra_admin" {
  length      = 24
  special     = false
  min_numeric = 1
  min_upper   = 1
  min_lower   = 1
}

# Kestra database password
resource "random_password" "kestra_db" {
  length  = 24
  special = false
}

# n8n admin password
resource "random_password" "n8n_admin" {
  length  = 24
  special = false
}

# Metabase admin password
resource "random_password" "metabase_admin" {
  length  = 24
  special = false
}

# Superset admin password
resource "random_password" "superset_admin" {
  length  = 24
  special = false
}

# Superset database password
resource "random_password" "superset_db" {
  length  = 24
  special = false
}

# Superset secret key (Flask SECRET_KEY for session signing)
resource "random_password" "superset_secret_key" {
  length  = 42
  special = false
}

# CloudBeaver admin password
resource "random_password" "cloudbeaver_admin" {
  length  = 24
  special = false
}

# Meilisearch master key — gates ALL API endpoints (read + write +
# admin). Generated with longer length (32) because the master key
# is the only auth layer between requesters and the index data;
# Meilisearch derives per-tenant API keys from this root.
resource "random_password" "meilisearch_master_key" {
  length  = 32
  special = false
}

# HedgeDoc session secret — signs the session cookie. 32 chars
# (HedgeDoc docs recommend >=32 random bytes).
resource "random_password" "hedgedoc_session_secret" {
  length  = 32
  special = false
}

# HedgeDoc Postgres password — dedicated DB, not shared.
resource "random_password" "hedgedoc_db_password" {
  length  = 24
  special = false
}

# HedgeDoc admin password — single seeded account that the deploy
# pipeline creates via `node /hedgedoc/bin/manage_users --add ...
# --pass ...` post-compose-up. With CMD_ALLOW_EMAIL_REGISTER=false
# this is the ONLY way to authenticate into HedgeDoc; CF Access at
# the edge gates "who can reach the login page" but is not the
# in-app identity.
resource "random_password" "hedgedoc_admin" {
  length  = 24
  special = false
}

# Planka session/token signing key. Planka derives JWT + session
# signing material from SECRET_KEY; 64 chars for a comfortable margin.
resource "random_password" "planka_secret_key" {
  length  = 64
  special = false
}

# Planka Postgres password — dedicated DB, not shared.
resource "random_password" "planka_db_password" {
  length  = 24
  special = false
}

# Planka admin password — the single account Planka seeds on first
# boot from DEFAULT_ADMIN_*. CF Access at the edge gates who reaches
# the login page; this is the in-app identity.
resource "random_password" "planka_admin" {
  length  = 24
  special = false
}

# PostgREST JWT signing secret. HS256 verification, so the secret
# length matters — 64 chars gives well over the 256-bit recommended
# entropy. Operators mint short-lived tokens with this secret to
# elevate from the anon role to a more-privileged Postgres role.
resource "random_password" "postgrest_jwt_secret" {
  length  = 64
  special = false
}

# LiteLLM master key — Bearer token for admin ops + /ui login.
# Length 32 because it's the single auth gate to every provider
# proxied behind it (Ollama, OpenAI, Anthropic, ...).
resource "random_password" "litellm_master_key" {
  length  = 32
  special = false
}

# LiteLLM salt key — hashes derived API keys before storing in DB.
# Operator can rotate to invalidate all student-issued keys at once.
resource "random_password" "litellm_salt_key" {
  length  = 32
  special = false
}

# LiteLLM Postgres password — dedicated DB, not shared.
resource "random_password" "litellm_db_password" {
  length  = 24
  special = false
}

# Lakekeeper Postgres password — dedicated DB, not shared. The
# catalog metadata (warehouses, namespaces, table pointers) lives
# in this DB; the actual Parquet data goes to object storage.
resource "random_password" "lakekeeper_db_password" {
  length  = 24
  special = false
}

# MLflow Postgres password — dedicated DB. Holds experiments, runs,
# metrics and the model registry; the artifacts themselves go to R2.
resource "random_password" "mlflow_db_password" {
  length  = 24
  special = false
}

# Cube API secret — signs and verifies the JWTs of Cube's REST, GraphQL and
# SQL APIs. Not a login: Cube has no user management, and Cloudflare Access
# is what keeps people out. This is what a BI tool outside the stack presents
# when it connects, which is why it is generated rather than left to a
# default and pushed to Infisical for the operator to copy out.
resource "random_password" "cube_api_secret" {
  length  = 48
  special = false
}

# The Data Contract CLI API's `x-api-key`. Required rather than optional:
# the service is deliberately allowed to reach private addresses on
# app-network so it can test contracts against postgres, trino, lakekeeper
# and garage, and without a key every endpoint answers to any container
# that can reach it.
resource "random_password" "datacontract_api_key" {
  length  = 48
  special = false
}

# The DuckDB server's Quack token. It is the server's only access control:
# whoever holds it can run any SQL, from every container on app-network.
# No special characters, because clients paste it into a SQL string literal
# (`TOKEN '...'`) where a quote would end the literal.
resource "random_password" "duckdb_quack_token" {
  length  = 48
  special = false
}

# Hue: the Django secret key, the admin account, and its Postgres.
#
# The secret key is not cosmetic. The image ships a HARDCODED one —
# `kasdlfjknasdfl3hbaksk3bwkasdfkasdfba23asdf`, readable by anyone who pulls
# the image — and Django signs session cookies with it, so leaving it in
# place means a forgeable session. 50 characters is what Django's own
# generator produces.
resource "random_password" "hue_secret_key" {
  length  = 50
  special = false
}

resource "random_password" "hue_admin_password" {
  length  = 24
  special = false
}

resource "random_password" "hue_db_password" {
  length  = 24
  special = false
}

# MindsDB: the application account (both its HTTP API and its MySQL wire
# protocol read it) and its Postgres. Without the first, the SQL endpoint
# answers unauthenticated and the wire accepts `mindsdb` with no password.
resource "random_password" "mindsdb_password" {
  length  = 24
  special = false
}

resource "random_password" "mindsdb_db_password" {
  length  = 24
  special = false
}

# Hive Metastore Postgres password — dedicated DB. Holds the catalogue:
# databases, tables, columns and the locations their files live at.
resource "random_password" "hive_db_password" {
  length  = 24
  special = false
}

# Cassandra superuser password. The image's only seedable account is the
# built-in `cassandra` superuser with the password `cassandra`; the admin
# hook creates `nexus-cassandra` with this password and then drops that
# default. `special = false` because the value is interpolated into a
# single-quoted CQL string literal.
resource "random_password" "cassandra_admin" {
  length  = 24
  special = false
}

# Apicurio Registry Postgres password — dedicated DB. Holds the schemas,
# their versions and the compatibility rules.
resource "random_password" "apicurio_db_password" {
  length  = 24
  special = false
}

# Keycloak Postgres password — dedicated DB. Holds realms, clients, users
# and sessions.
resource "random_password" "keycloak_db_password" {
  length  = 24
  special = false
}

# Keycloak admin password — the permanent admin of the master realm. The
# keycloak services hook creates that account and sets this password on it;
# it is pushed to Infisical and never reaches the Keycloak container.
resource "random_password" "keycloak_admin_password" {
  length  = 24
  special = false
}

# Keycloak bootstrap password. Keycloak creates the throwaway `nexus-bootstrap`
# admin from it on the first start against an empty database; the services
# hook then creates the permanent admin and deletes that account. This value
# therefore unlocks nothing once the hook has run, which is why it is the only
# admin credential the container sees — and why it is not pushed to Infisical.
resource "random_password" "keycloak_bootstrap_password" {
  length  = 24
  special = false
}

# Langfuse (LLM observability). Four stores, all dedicated to this stack,
# and each gets its own credential so none of them doubles as another.
#
# `special = false` throughout, and for the ClickHouse password it is not
# only house style: Langfuse's web entrypoint interpolates
# CLICKHOUSE_PASSWORD into a migration URL query string and warns that
# `& = # ? % + @` and spaces break it. The Postgres password likewise goes
# into a DATABASE_URL, where Prisma needs `@ : / % # ?` percent-encoded.
resource "random_password" "langfuse_db_password" {
  length  = 24
  special = false
}

resource "random_password" "langfuse_clickhouse_password" {
  length  = 24
  special = false
}

resource "random_password" "langfuse_redis_password" {
  length  = 24
  special = false
}

# NEXTAUTH_SECRET signs session cookies; SALT hashes API keys.
resource "random_password" "langfuse_nextauth_secret" {
  length  = 48
  special = false
}

resource "random_password" "langfuse_salt" {
  length  = 32
  special = false
}

# ENCRYPTION_KEY: random_bytes rather than random_password because the format
# is fixed. Langfuse validates it as exactly 64 characters and documents it
# as 256 bits of hex (`openssl rand -hex 32`); 32 bytes rendered as hex is
# precisely that. A random_password would be rejected at startup.
resource "random_bytes" "langfuse_encryption_key" {
  length = 32
}

# The web UI login for the headlessly initialised admin user. Langfuse's
# initialiser only requires 8+ characters (isValidPassword in
# credentialsServerUtils.ts); the sign-up form's complexity rule does not
# apply to it, and sign-up is disabled on this stack anyway.
resource "random_password" "langfuse_admin" {
  length  = 24
  special = false
}

# A project API key pair, created by the headless initialiser, so SDK
# clients have credentials without anyone clicking through the UI. The
# `pk-lf-` / `sk-lf-` + UUID shape is exactly what Langfuse's own
# generateKeySet() produces. The UUID is cut from random bytes in
# outputs.tf, because random_uuid would print it.
resource "random_bytes" "langfuse_public_key" {
  length = 16
}

resource "random_bytes" "langfuse_secret_key" {
  length = 16
}

locals {
  uuid_parts = "^(.{8})(.{4})(.{4})(.{4})(.{12})$"
}

# Apache Airflow — admin login, dedicated Postgres, and three keys every
# Airflow component must share. Left unset, each container generates its own
# JWT secret and API secret key (checked: two fresh containers of the pinned
# image report different values), and a token signed in one is not
# verifiable in another.
resource "random_password" "airflow_admin" {
  length  = 24
  special = false
}

resource "random_password" "airflow_db" {
  length  = 24
  special = false
}

resource "random_password" "airflow_jwt_secret" {
  length  = 48
  special = false
}

resource "random_password" "airflow_api_secret_key" {
  length  = 48
  special = false
}

# Fernet key for connection and variable encryption: base64 of 32 random
# bytes, the same shape as openmetadata_fernet_key. Airflow's Fernet decodes
# with urlsafe_b64decode, which accepts the standard alphabet too — checked
# against the pinned image with a key containing both `+` and `/`.
resource "random_bytes" "airflow_fernet_key" {
  length = 32
}

# Temporal Postgres password — dedicated DB. Holds workflow executions,
# history and the visibility index the Web UI queries.
resource "random_password" "temporal_db_password" {
  length  = 24
  special = false
}

# Unity Catalog Postgres password — the metastore, not the data.
# Table contents live in Cloudflare R2; this database holds the catalog
# (catalogs, schemas, table pointers, credentials) and is what
# s3_restore.standard_targets() carries across a rebuild teardown as a
# pg_dump. Upstream defaults to an H2 file, which nothing could restore.
#
# special = false for the same reason as every other password here: the
# value travels through docker-compose interpolation and a JDBC URL, and
# both have characters they would rather not see.
resource "random_password" "unity_catalog_db_password" {
  length  = 24
  special = false
}

# Qdrant API key — the only credential in front of every collection, over
# REST and gRPC alike. Qdrant treats an EMPTY key as no key and starts
# unauthenticated, so the renderer and the compose file both refuse one.
# 32 characters, the same as the Meilisearch master key it resembles;
# `special = false` because it travels through a compose .env and an HTTP
# header, and gains nothing from the extra character class.
resource "random_password" "qdrant_api_key" {
  length  = 32
  special = false
}

# Langflow superuser password. Langflow refuses to start with auto-login
# off and an empty superuser password, and rejects the legacy "langflow".
# It sets the password on first start only: an existing user keeps the one
# it was created with, so this value matches the login only for the data
# directory it was first used on.
resource "random_password" "langflow_superuser" {
  length  = 24
  special = false
}

# Langflow encrypts stored credentials (API keys in flows) with this key.
# A changed key makes every stored credential unreadable, which is why it is
# set explicitly rather than left to the file Langflow would generate.
#
# Exactly 43 characters. From 32 characters on, Langflow pads the string
# and hands it to Fernet as a base64 key, which must decode to 32 bytes:
# 43 characters do, 48 decode to 36 and every save of a credential fails
# ("Fernet key must be 32 url-safe base64-encoded bytes", checked against
# ensure_fernet_key in 1.13.0). Below 32 it would hash the string instead.
resource "random_password" "langflow_secret_key" {
  length  = 43
  special = false
}

# Label Studio admin password. Its own minimum is 8 characters.
resource "random_password" "label_studio_admin" {
  length  = 24
  special = false
}

# Label Studio API token for the admin, so notebooks can use the SDK
# without a UI visit. Label Studio applies it only at 6+ characters.
resource "random_password" "label_studio_user_token" {
  length  = 40
  special = false
}

# Memgraph password for the nexus-memgraph account. Created on the first
# start with an empty data directory; later starts keep the existing user.
resource "random_password" "memgraph" {
  length  = 24
  special = false
}

# Open WebUI admin password. Open WebUI creates the admin only while its
# user table is empty, so like the three above it is kept across a rebuild
# teardown (teardown.yml excludes it) to stay matched to the restored
# account.
resource "random_password" "open_webui_admin" {
  length  = 24
  special = false
}

# Open WebUI session-signing key. Stable for the same reason: a new key
# with a restored data directory would sign everyone out.
resource "random_password" "open_webui_secret_key" {
  length  = 48
  special = false
}

# Flowise owner password. Flowise refuses a password without a lower- and
# upper-case letter, a digit and a special character ("Invalid Password",
# measured on 3.1.4), so the minima are set and the special characters are
# limited to two that travel safely through .env, JSON and a shell.
# Excluded from the rebuild teardown's destroy: the restored database
# keeps the account it was registered with.
resource "random_password" "flowise_admin" {
  length           = 24
  special          = true
  override_special = "-_"
  min_lower        = 1
  min_upper        = 1
  min_numeric      = 1
  min_special      = 1
}

resource "random_password" "flowise_db" {
  length  = 24
  special = false
}

# Open Notebook: one shared password for the UI and the REST API.
resource "random_password" "open_notebook" {
  length  = 24
  special = false
}

# Encrypts the provider credentials Open Notebook stores in its database.
# Kept across a rebuild teardown (teardown.yml excludes it): a new key with
# a restored database would make every stored credential unreadable.
resource "random_password" "open_notebook_encryption_key" {
  length  = 48
  special = false
}

# SurrealDB root user for Open Notebook. Kept across a rebuild teardown for
# the same reason as the key: the restored database holds the user it was
# created with.
resource "random_password" "open_notebook_db" {
  length  = 24
  special = false
}

# NiFi single-user password. NiFi needs at least 12 characters and
# otherwise falls back to a random login it only prints to its log. It is
# set from the environment on every start, so it needs no preserving.
resource "random_password" "nifi" {
  length  = 24
  special = false
}

# Encrypts the sensitive properties inside a NiFi flow. Kept across a
# rebuild teardown (teardown.yml excludes it): the restored flow can only
# be decrypted with the key it was written with.
resource "random_password" "nifi_sensitive_props_key" {
  length  = 32
  special = false
}

# StarRocks root password. stacks/starrocks/start.sh sets it on the first
# start and hands it to the image's scripts afterwards. Kept across a
# rebuild teardown (teardown.yml excludes it): the restored FE metadata
# holds the password root was given, and with a different one the image's
# own start script fails and shuts the container down.
resource "random_password" "starrocks_root" {
  length  = 24
  special = false
}

# Bytebase: its metadata database, and the workspace admin bytebase-init
# claims on first start (the first sign-up becomes the admin). Alphanumeric
# because the database password sits inside the PG_URL connection string.
resource "random_password" "bytebase_db" {
  length  = 24
  special = false
}

resource "random_password" "bytebase_admin" {
  length  = 24
  special = false
}

# Hasura: its database (also the metadata store) and the admin secret every
# request needs. Alphanumeric for the same connection-string reason.
resource "random_password" "hasura_db" {
  length  = 24
  special = false
}

resource "random_password" "hasura_admin_secret" {
  length  = 32
  special = false
}

# Valkey requirepass. Written into a config file at container start, never
# onto the command line.
resource "random_password" "valkey" {
  length  = 32
  special = false
}

# ParadeDB, Docling Serve, Lightdash, Ray and Mathesar. All alphanumeric:
# the database passwords go into connection settings, the admin passwords
# into JSON or a Django command, the Ray token into an HTTP header.
resource "random_password" "paradedb" {
  length  = 24
  special = false
}

resource "random_password" "docling_api_key" {
  length  = 32
  special = false
}

resource "random_password" "lightdash_db" {
  length  = 24
  special = false
}

resource "random_password" "lightdash_secret" {
  length  = 48
  special = false
}

resource "random_password" "lightdash_s3" {
  length  = 24
  special = false
}

resource "random_password" "lightdash_admin" {
  length  = 24
  special = false
}

resource "random_password" "ray_auth_token" {
  length  = 32
  special = false
}

resource "random_password" "mathesar_db" {
  length  = 24
  special = false
}

resource "random_password" "mathesar_secret_key" {
  length  = 50
  special = false
}

resource "random_password" "mathesar_admin" {
  length  = 24
  special = false
}

# Dremio, AnythingLLM, SQL Server and Conduit. Alphanumeric, like the rest.
# SQL Server refuses passwords without three of four character classes, so
# its two also carry minimum counts of upper, lower and digits.
resource "random_password" "dremio_admin" {
  length  = 24
  special = false
}

resource "random_password" "anythingllm" {
  length  = 24
  special = false
}

resource "random_password" "anythingllm_jwt_secret" {
  length  = 48
  special = false
}

resource "random_password" "mssql_sa" {
  length      = 24
  special     = false
  min_upper   = 2
  min_lower   = 2
  min_numeric = 2
}

resource "random_password" "mssql" {
  length      = 24
  special     = false
  min_upper   = 2
  min_lower   = 2
  min_numeric = 2
}

resource "random_password" "conduit_api_token" {
  length  = 32
  special = false
}

# RabbitMQ, Mosquitto, Node-RED, MySQL and RStudio. Alphanumeric, like
# the rest: they go into JSON, SQL and config files.
resource "random_password" "rabbitmq" {
  length  = 24
  special = false
}

resource "random_password" "mosquitto" {
  length  = 24
  special = false
}

resource "random_password" "node_red_admin" {
  length  = 24
  special = false
}

resource "random_password" "node_red_credential_secret" {
  length  = 32
  special = false
}

resource "random_password" "mysql_root" {
  length  = 24
  special = false
}

resource "random_password" "mysql" {
  length  = 24
  special = false
}

resource "random_password" "rstudio" {
  length  = 24
  special = false
}

# NATS, OpenBao, Jena Fuseki and Zeppelin.
resource "random_password" "nats" {
  length  = 24
  special = false
}

# OpenBao's static seal key: exactly 32 bytes (AES-256), passed as 64 hex
# characters. It unseals the server on every start. Regenerated by a rebuild
# teardown together with the volume it encrypts.
resource "random_bytes" "openbao_unseal_key" {
  length = 32
}

resource "random_password" "openbao_admin" {
  length  = 24
  special = false
}

resource "random_password" "jena_fuseki_admin" {
  length  = 24
  special = false
}

resource "random_password" "zeppelin_admin" {
  length  = 24
  special = false
}

# SearXNG, SurrealDB and BookStack.
resource "random_password" "searxng_secret" {
  length  = 32
  special = false
}

resource "random_password" "surrealdb" {
  length  = 24
  special = false
}

# Laravel's APP_KEY for AES-256-CBC: exactly 32 characters, used as raw
# key bytes. Regenerated by a rebuild teardown together with the database
# it encrypts sessions and secrets for.
resource "random_password" "bookstack_app_key" {
  length  = 32
  special = false
}

resource "random_password" "bookstack_db" {
  length  = 24
  special = false
}

resource "random_password" "bookstack_db_root" {
  length  = 24
  special = false
}

resource "random_password" "bookstack_admin" {
  length  = 24
  special = false
}

# DragonflyDB, Oracle Database Free, ArcadeDB, Milvus, Apache Fluss
resource "random_password" "dragonfly" {
  length  = 24
  special = false
}

# Oracle Free: nexus_oracle (the schema user in FREEPDB1) and SYS/SYSTEM.
# Oracle allows at most 30 bytes.
resource "random_password" "oracle" {
  length  = 24
  special = false
}

resource "random_password" "oracle_system" {
  length  = 24
  special = false
}

# ArcadeDB: nexus-arcadedb (created by arcadedb-init) and the built-in root.
resource "random_password" "arcadedb" {
  length  = 24
  special = false
}

resource "random_password" "arcadedb_root" {
  length  = 24
  special = false
}

# Milvus: nexus-milvus (created by milvus-init) and the built-in root.
# Milvus allows at most 72 characters.
resource "random_password" "milvus" {
  length  = 24
  special = false
}

resource "random_password" "milvus_root" {
  length  = 24
  special = false
}

# Fluss SASL/PLAIN: must not contain , : " ; or \ (alphanumeric here).
resource "random_password" "fluss" {
  length  = 24
  special = false
}

# Pinot basic auth: written into a properties file and an Authorization
# header, so alphanumeric only.
resource "random_password" "pinot" {
  length  = 24
  special = false
}

# Druid: `admin` for people, `druid_system` for the processes among themselves,
# and the metadata database.
resource "random_password" "druid_admin" {
  length  = 24
  special = false
}

resource "random_password" "druid_system" {
  length  = 32
  special = false
}

resource "random_password" "druid_db" {
  length  = 24
  special = false
}

# DataHub. The five keys below all have a public default or none at all:
# sessions, service-to-service calls, access tokens (signing key and salt),
# and the encryption of the credentials that recipes use.
resource "random_password" "datahub_admin" {
  length  = 24
  special = false
}

resource "random_password" "datahub_db" {
  length  = 24
  special = false
}

# Base64-decoded by DataHub into an HS256 key, which needs 32 bytes or more.
resource "random_password" "datahub_token_signing" {
  length  = 64
  special = false
}

resource "random_password" "datahub_token_salt" {
  length  = 32
  special = false
}

resource "random_password" "datahub_secret" {
  length  = 64
  special = false
}

resource "random_password" "datahub_system_client" {
  length  = 48
  special = false
}

resource "random_password" "datahub_encryption" {
  length  = 48
  special = false
}

# Baserow, Directus, Grist, Arize Phoenix, ZenML
# Baserow: the admin account baserow-init claims as the stack user.
resource "random_password" "baserow_admin" {
  length  = 24
  special = false
}

# Directus: token signing secret, the admin and its own PostgreSQL.
resource "random_password" "directus_secret" {
  length  = 48
  special = false
}

resource "random_password" "directus_admin" {
  length  = 24
  special = false
}

resource "random_password" "directus_db" {
  length  = 24
  special = false
}

# Grist: session secret. Logins come from Cloudflare Access, so no password.
resource "random_password" "grist_session_secret" {
  length  = 48
  special = false
}

# Arize Phoenix: token signing secret (32+ characters with a digit and a
# lowercase letter, enforced below and in the renderer) and the initial
# password of admin@localhost.
resource "random_password" "phoenix_secret" {
  length      = 64
  special     = false
  min_numeric = 1
  min_lower   = 1
}

resource "random_password" "phoenix_admin" {
  length  = 24
  special = false
}

# ZenML: nexus-admin, the JWT signing key and the secrets-store key.
resource "random_password" "zenml_admin" {
  length  = 24
  special = false
}

resource "random_password" "zenml_jwt_secret" {
  length  = 48
  special = false
}

resource "random_password" "zenml_encryption_key" {
  length  = 48
  special = false
}

# DataOps TestGen, Entropy Data, Marmot, Evidently, ODD Platform
# DataOps TestGen: nexus-admin, the keys that encrypt stored target-database
# credentials, the JWT signing key (base64 of 32 bytes, as TestGen decodes
# it) and its own PostgreSQL.
resource "random_password" "testgen" {
  length  = 24
  special = false
}

resource "random_password" "testgen_decrypt_salt" {
  length  = 24
  special = false
}

resource "random_password" "testgen_decrypt" {
  length  = 24
  special = false
}

resource "random_bytes" "testgen_jwt_key" {
  length = 32
}

resource "random_password" "testgen_db" {
  length  = 24
  special = false
}

# Entropy Data: its PostgreSQL only. Accounts are created by their users.
resource "random_password" "entropy_data_db" {
  length  = 24
  special = false
}

# Marmot: the admin password marmot-init sets, its PostgreSQL, and the key
# for stored source credentials (base64 of exactly 32 bytes, or Marmot
# refuses to start).
resource "random_password" "marmot_admin" {
  length  = 24
  special = false
}

resource "random_password" "marmot_db" {
  length  = 24
  special = false
}

resource "random_bytes" "marmot_encryption_key" {
  length = 32
}

# Evidently: the secret every write must carry; reading has no login.
resource "random_password" "evidently_secret" {
  length  = 32
  special = false
}

# ODD Platform: the login-form account nexus-admin and its PostgreSQL.
resource "random_password" "odd_platform" {
  length  = 24
  special = false
}

resource "random_password" "odd_platform_db" {
  length  = 24
  special = false
}

# QuestDB PostgreSQL-wire password
# QuestDB ships `pg.user=admin` / `pg.password=quest` as documented defaults.
# The port is not published, but it is on app-network where every other
# stack can reach it, so both are overridden. No special characters needed
# here — QuestDB validates nothing on start, unlike OpenSearch below.
# InfluxDB admin password and API token. Two secrets rather than one:
# the password signs in to the web UI, the token is what Telegraf and
# every API client actually present. Leaking one does not hand over the
# other, and the token can be rotated without touching the login.
# `special = false` because both travel through a compose .env and an
# Infisical payload, and neither needs the extra character class.
# Nussknacker Designer admin password. The image ships five demo
# accounts whose passwords equal their usernames (admin/admin and
# friends); this replaces all of them with one generated credential for
# `nexus-nussknacker`, written into a rendered users.conf. `special =
# false` because the value lands in a HOCON file where quoting rules
# would otherwise have to be reasoned about.
resource "random_password" "nussknacker_admin" {
  length  = 24
  special = false
}

resource "random_password" "influxdb_admin" {
  length  = 24
  special = false
}

resource "random_password" "influxdb_token" {
  length  = 48
  special = false
}

# Neo4j admin password, for `nexus-neo4j`. The image seeds the built-in
# `neo4j` user with it, and the admin-setup hook then creates `nexus-neo4j`
# with the same value and drops `neo4j`. `special = false` is load-bearing:
# the hook embeds the value in a Cypher string literal, and
# service_env._render_neo4j refuses anything but letters and digits.
resource "random_password" "neo4j_admin" {
  length  = 24
  special = false
}

# MongoDB root password for `nexus-mongodb`, plus mongo-express's session
# secret. `special = false` on the password is load-bearing rather than a
# preference: it is embedded verbatim in mongo-express's connection URL
# (`mongodb://nexus-mongodb:<pw>@mongodb:27017/`), where `@`, `:`, `/` and `%`
# would need percent-encoding. The session secret replaces the image's
# default of the literal string `secret`.
resource "random_password" "mongodb_root" {
  length  = 32
  special = false
}

resource "random_password" "mongodb_express_session" {
  length  = 48
  special = false
}

resource "random_password" "questdb_pg" {
  length  = 24
  special = false
}

# OpenSearch (standalone stack) admin password
# Same forced exception as the Marquez one below, and the note there
# explains why counting these is the wrong thing to remember. The reason:
# OpenSearch validates OPENSEARCH_INITIAL_ADMIN_PASSWORD on start and
# refuses a password without a special character. `override_special` keeps
# the value inert in a shell, a compose .env parser and a YAML scalar, and
# the min_* floors make all four required classes guaranteed rather than
# probable — a draw missing one fails the start intermittently.
resource "random_password" "opensearch_admin" {
  length           = 24
  special          = true
  override_special = "-_."
  min_upper        = 1
  min_lower        = 1
  min_numeric      = 1
  min_special      = 1
}

# Marquez OpenSearch admin password
# `special = true` here is an exception, and the rule is what to remember
# rather than the count: passwords in this file avoid special characters
# because string-form entrypoints interpolate credentials into shell text
# (#695). The exceptions are the services that validate the password on
# start and refuse one without a special character — grep `special *= *true`
# for the current set. This is forced: since
# 2.12 OpenSearch validates OPENSEARCH_INITIAL_ADMIN_PASSWORD
# against `(?=.*[A-Z])(?=.*[^a-zA-Z\d])(?=.*[0-9])(?=.*[a-z]).{8,}` plus a
# zxcvbn strength check, and refuses to start without a special character.
#
# `override_special` keeps the reason the rest of the file avoids them: only
# `-`, `_` and `.` are drawn, none of which mean anything to a shell, a
# docker-compose .env parser, or a YAML scalar. The min_* floors make all
# four required character classes guaranteed rather than probable — a random
# draw missing one would fail the container's start intermittently, which is
# the worst kind of failure to debug.
resource "random_password" "marquez_opensearch_admin" {
  length           = 24
  special          = true
  override_special = "-_."
  min_upper        = 1
  min_lower        = 1
  min_numeric      = 1
  min_special      = 1
}

# Marquez lineage database password
# The lineage graph (jobs, datasets, runs, and the edges between them) is
# the only state Marquez holds — it has no user accounts of its own, so
# this is the stack's single credential.
resource "random_password" "marquez_db_password" {
  length  = 24
  special = false
}

# Mage AI admin password
resource "random_password" "mage_admin" {
  length  = 24
  special = false
}

# SFTPGo admin (web UI / REST API) and default user (SFTP login)
resource "random_password" "sftpgo_admin" {
  length  = 24
  special = false
}

resource "random_password" "sftpgo_user" {
  length  = 24
  special = false
}

# Hoppscotch secrets
resource "random_password" "hoppscotch_db" {
  length  = 24
  special = false
}

resource "random_password" "hoppscotch_jwt" {
  length  = 32
  special = false
}

resource "random_password" "hoppscotch_session" {
  length  = 32
  special = false
}

resource "random_password" "hoppscotch_encryption" {
  length  = 32
  special = false
}

# Meltano database password
resource "random_password" "meltano_db" {
  length  = 24
  special = false
}

# Soda database password
resource "random_password" "soda_db" {
  length  = 24
  special = false
}

# Evidence database password
resource "random_password" "evidence_db" {
  length  = 24
  special = false
}

# PostgreSQL password
resource "random_password" "postgres" {
  length  = 24
  special = false
}

# pg_ducklake password
resource "random_password" "pgducklake" {
  length  = 24
  special = false
}

# TimescaleDB superuser password (nexus-timescaledb). Dedicated instance, not
# the shared postgres. `special = false` because it travels through a compose
# .env and an Infisical payload, and a libpq connection string breaks on
# unescaped `@`, `:` or `/`.
resource "random_password" "timescaledb" {
  length  = 24
  special = false
}

# RedPanda SASL admin password (for external Kafka access)
resource "random_password" "redpanda_admin" {
  length  = 24
  special = false
}

# Prefect database password
resource "random_password" "prefect_db" {
  length  = 24
  special = false
}

# pgAdmin password
resource "random_password" "pgadmin" {
  length  = 24
  special = false
}

# RustFS root password
resource "random_password" "rustfs_root" {
  length  = 24
  special = false
}

# SeaweedFS admin password
resource "random_password" "seaweedfs_admin" {
  length  = 24
  special = false
}

# Garage admin token
resource "random_password" "garage_admin_token" {
  length  = 32
  special = false
}

# Garage RPC secret (must be 32 bytes hex-encoded = 64 hex chars)
resource "random_bytes" "garage_rpc_secret" {
  length = 32 # Generates 64 hex characters (32 bytes in hex)
}

# LakeFS database password
resource "random_password" "lakefs_db" {
  length  = 24
  special = false
}

# LakeFS auth encryption secret
resource "random_password" "lakefs_encrypt_secret" {
  length  = 32
  special = false
}

# LakeFS admin access key (16 chars, uppercase alphanumeric like AWS)
resource "random_password" "lakefs_admin_access_key" {
  length  = 16
  special = false
  upper   = true
  lower   = false
  numeric = true
}

# LakeFS admin secret key
resource "random_password" "lakefs_admin_secret_key" {
  length  = 40
  special = false
}

# Filestash admin password
resource "random_password" "filestash_admin" {
  length  = 24
  special = false
}

# Windmill admin password
resource "random_password" "windmill_admin" {
  length  = 24
  special = false
}

# Windmill database password
resource "random_password" "windmill_db" {
  length  = 24
  special = false
}

# Windmill superadmin secret (for API automation)
resource "random_password" "windmill_superadmin_secret" {
  length  = 32
  special = false
}

# OpenMetadata admin password
# Note: OpenMetadata requires at least 1 special character (PasswordUtil.java)
# override_special restricts to chars safe in JSON strings and shell heredocs
resource "random_password" "openmetadata_admin" {
  length           = 24
  special          = true
  override_special = "!@#%^*()_+"
}

# OpenMetadata database password
resource "random_password" "openmetadata_db" {
  length  = 24
  special = false
}

# OpenMetadata Airflow password
resource "random_password" "openmetadata_airflow" {
  length  = 24
  special = false
}

# OpenMetadata Fernet key (base64-encoded 32-byte key for Airflow encryption)
resource "random_bytes" "openmetadata_fernet_key" {
  length = 32
}

# ClickHouse admin password
resource "random_password" "clickhouse_admin" {
  length  = 24
  special = false
}

# Gitea admin password
resource "random_password" "gitea_admin" {
  length  = 24
  special = false
}

# Gitea user password (for user_email account - shared with students)
resource "random_password" "gitea_user" {
  length  = 24
  special = false
}

# Gitea database password
resource "random_password" "gitea_db" {
  length  = 24
  special = false
}

# Forgejo admin password
# `special = false` is load-bearing beyond password strength. These values
# are interpolated into the entrypoint scripts of the workspace stacks
# (jupyter, marimo, code-server, meltano, prefect), where compose's
# string-form `entrypoint:` is run through `sh -c` before bash parses it —
# so a value containing `"`, `$` or a backtick would be substituted into
# the script TEXT rather than into a variable. Alphanumeric-only keeps
# that harmless. Raising entropy via `special = true` would need the
# entrypoints converted to the list form first (see the follow-up issue).
resource "random_password" "forgejo_admin" {
  length  = 24
  special = false
}

# Forgejo user password (for user_email account - shared with students)
resource "random_password" "forgejo_user" {
  length  = 24
  special = false
}

# Forgejo database password
resource "random_password" "forgejo_db" {
  length  = 24
  special = false
}

# Forgejo Actions runner registration secret.
#
# random_bytes rather than random_password because the format is not free:
# Forgejo requires exactly 40 hexadecimal characters, of which the first
# 16 are the runner's identifier and the remaining 24 the secret proper.
# 20 bytes rendered as hex is precisely that. A random_password with
# special=false would emit mixed-case alphanumerics and be rejected.
#
# Both halves of the offline registration read this one value, but not
# the same way: the server side pipes it through `forgejo-cli actions
# register --secret-stdin=1` so it never enters argv, while the runner
# side has only `create-runner-file --secret <value>` — upstream gives
# it no stdin or file form. Do not "simplify" the server side to match
# the runner; that would put the secret back in the process list. That is what
# lets a runner register with no human pasting a single-use token, and
# what lets the pairing survive a teardown/spin-up cycle unchanged.
resource "random_bytes" "forgejo_runner_secret" {
  length = 20
}

# Wiki.js
resource "random_password" "wikijs_admin" {
  length  = 24
  special = false
}

resource "random_password" "wikijs_db" {
  length  = 24
  special = false
}

# Woodpecker CI
resource "random_password" "woodpecker_agent_secret" {
  length  = 64
  special = false
}

# NocoDB admin password
resource "random_password" "nocodb_admin" {
  length  = 24
  special = false
}

# NocoDB database password
resource "random_password" "nocodb_db" {
  length  = 24
  special = false
}

# NocoDB JWT secret
resource "random_password" "nocodb_jwt_secret" {
  length  = 32
  special = false
}

# Dify admin password
resource "random_password" "dify_admin" {
  length  = 24
  special = false
}

# Dify database password
resource "random_password" "dify_db" {
  length  = 24
  special = false
}

# Dify Redis password
resource "random_password" "dify_redis" {
  length  = 24
  special = false
}

# Dify secret key (session/encryption)
resource "random_password" "dify_secret_key" {
  length  = 42
  special = false
}

# Dify Weaviate API key
resource "random_password" "dify_weaviate_api_key" {
  length  = 32
  special = false
}

# Dify sandbox API key
resource "random_password" "dify_sandbox_api_key" {
  length  = 32
  special = false
}

# Dify plugin daemon key
resource "random_password" "dify_plugin_daemon_key" {
  length  = 48
  special = false
}

# Dify plugin inner API key
resource "random_password" "dify_plugin_inner_api_key" {
  length  = 48
  special = false
}

# Dinky admin password
resource "random_password" "dinky_admin" {
  length  = 24
  special = false
}

# Appsmith encryption keys
resource "random_password" "appsmith_encryption_password" {
  length  = 32
  special = false
}

resource "random_password" "appsmith_encryption_salt" {
  length  = 32
  special = false
}

# Note: Hetzner Object Storage bucket is created in control-plane/main.tf
# to persist through teardown. The bucket name is passed via hetzner_s3_bucket variable.

# =============================================================================
# Firewall
# =============================================================================

resource "hcloud_firewall" "main" {
  name = "${local.resource_prefix}-fw"

  # By default: No inbound rules = Zero Entry (all traffic via Cloudflare Tunnel)
  # When firewall_rules are configured, dynamic inbound rules allow external TCP access
  dynamic "rule" {
    for_each = var.firewall_rules
    content {
      direction = "in"
      protocol  = rule.value.protocol
      port      = tostring(rule.value.port)
      # source_ips is guaranteed non-empty by the firewall_rules variable's
      # validation block (see tofu/stack/variables.tf). An empty list would
      # have silently meant "allow all" under the previous fallback — now
      # the operator must say so explicitly.
      source_ips = rule.value.source_ips
    }
  }
}

# SSH Setup Firewall (temporary, attached via workflow)
resource "hcloud_firewall" "ssh_setup" {
  name = "${local.resource_prefix}-ssh-setup-fw"

  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "22"
    source_ips = ["0.0.0.0/0", "::/0"]
  }

  # No apply_to block - attachment happens via API in spin-up workflow
  # This ensures port 22 is only open during tunnel installation
}

# =============================================================================
# Server
# =============================================================================

resource "hcloud_server" "main" {
  name         = local.resource_prefix
  server_type  = var.server_type
  location     = var.server_location
  image        = var.server_image
  ssh_keys     = [hcloud_ssh_key.main.id]
  firewall_ids = [hcloud_firewall.main.id]

  # IPv6-only mode: Disable public IPv4 to reduce costs
  # Note: Cloudflare Tunnel works over IPv6, so no public IPv4 is needed
  public_net {
    ipv4_enabled = !var.ipv6_only
    ipv6_enabled = true
  }

  labels = {
    environment = "production"
    managed_by  = "opentofu"
  }

  # The guard and the two markers below were written for the removed
  # snapshot lifecycle, whose servers booted from a disk image that had
  # already been provisioned. Every server is now built from the base
  # image, so the heavy path always runs; the guard is left in place
  # because the readiness gate depends on the tmpfs marker, and
  # simplifying it means changing user_data, which wants its own
  # spin-up test.
  #
  # Two markers, deliberately on different filesystems:
  #
  #   /opt/docker-server/.image-provisioned  (disk, survives into a
  #       snapshot)  — "this disk has been through the heavy path".
  #   /run/nexus-setup-complete  (tmpfs, CANNOT survive into a
  #       snapshot) — "this boot is ready".
  #
  # The tmpfs marker is what makes the readiness gate correct on a
  # restored server. The old disk marker .setup-complete is still
  # written on the heavy path so the existing spin-up.yml gate keeps
  # working unchanged on a fresh server, but it is useless for a
  # restore: it is already in the image, so a gate probing it would
  # pass instantly — possibly before sshd and Docker are up.
  #
  # The tmpfs marker is written by a systemd unit, NOT from this
  # script. cloud-init's scripts-user module is PER_INSTANCE, so it
  # does not run again on a plain reboot — a marker touched from here
  # would be missing for the rest of the server's life after its first
  # reboot, and a warm spin-up (server already running, the common
  # case) would then hang on the gate for six minutes and fail.
  # A unit ordered After=docker.service runs on every boot and lands
  # the marker only once Docker is actually up, which makes it a
  # stronger readiness signal than "cloud-init finished" as well.
  user_data = <<-EOT
    #!/bin/bash
    set -e${local.record_storage_area}

    # Non-interactive apt for everything below. `-y` only answers apt's
    # own yes/no prompts; a package whose debconf question is priority
    # medium or higher still opens an ncurses dialog and then blocks
    # FOREVER, because a cloud-init boot has no tty to answer it.
    #
    # That is not a slow boot the readiness gate can wait out — it is a
    # permanent hang, and no timeout is large enough. Observed on
    # 2026-08-24: keyboard-configuration 1.226ubuntu1.1 asked for the
    # keyboard layout, every cold spin-up stalled, and the 6-minute gate
    # failed the workflow with "cloud-init did not complete".
    #
    # This had worked for months purely because no upgraded package
    # happened to ask anything. That is luck, not a property.
    export DEBIAN_FRONTEND=noninteractive
    # needrestart has shipped enabled since 22.04 and prompts about
    # restarting services after a library upgrade. `a` applies
    # automatically.
    export NEEDRESTART_MODE=a

    if [ ! -f /opt/docker-server/.image-provisioned ]; then
      # ----- Heavy path: fresh Ubuntu image, provision from scratch -----

      # Update system.
      # --force-confold keeps the existing config file when a package
      # ships a changed one. Without it dpkg asks which to keep — the
      # same class of hang as the debconf dialog above.
      apt-get update
      apt-get upgrade -y -o Dpkg::Options::=--force-confold

      # Install Docker
      curl -fsSL https://get.docker.com | sh
      command -v docker >/dev/null 2>&1 || { echo "FATAL: Docker installation failed" >&2; exit 1; }

      # Install security tools
      apt-get install -y fail2ban unattended-upgrades jq

      # Configure automatic security updates.
      # printf rather than a heredoc: a nested heredoc terminator must
      # sit at column 0 after Terraform strips the common indentation,
      # which silently breaks the moment this block is indented.
      printf '%s\n' \
        'APT::Periodic::Update-Package-Lists "1";' \
        'APT::Periodic::Unattended-Upgrade "1";' \
        'APT::Periodic::AutocleanInterval "7";' \
        > /etc/apt/apt.conf.d/20auto-upgrades

      systemctl enable fail2ban unattended-upgrades
      systemctl start fail2ban unattended-upgrades

      # Install cloudflared: one fixed release, checked before it runs as
      # root (#652). The version is the one .github/scripts/install-tool.sh
      # puts on the runner; tests/unit/test_action_pins.py keeps them equal.
      # Checksums: the release notes, equal to GitHub's asset digests.
      CLOUDFLARED_VERSION="2026.9.1"
      if [ "$(dpkg --print-architecture)" = "arm64" ]; then
        CLOUDFLARED_ARCH="arm64"
        CLOUDFLARED_SHA256="2a870d5bf6ea74d16c0923b804eabbf4943f1fd7c63a5c20fd41cc66b629c725"
      else
        CLOUDFLARED_ARCH="amd64"
        CLOUDFLARED_SHA256="3be76adc4185d36a0bfb4c2dd8663292f0ed363797f2180333b513b43c81d419"
      fi
      curl -fsSL --retry 3 --output cloudflared.deb "https://github.com/cloudflare/cloudflared/releases/download/$CLOUDFLARED_VERSION/cloudflared-linux-$CLOUDFLARED_ARCH.deb"
      echo "$CLOUDFLARED_SHA256  cloudflared.deb" | sha256sum -c - || { echo "FATAL: cloudflared.deb does not match its pinned checksum" >&2; exit 1; }
      dpkg -i cloudflared.deb
      rm cloudflared.deb
      command -v cloudflared >/dev/null 2>&1 || { echo "FATAL: cloudflared installation failed" >&2; exit 1; }

      # Create app directories
      mkdir -p /opt/docker-server/stacks

      # Create Docker network
      docker network create app-network || true

      # Boot-readiness unit. Installed once, runs on every boot —
      # including reboots and snapshot restores, neither of which
      # re-runs this script. Ordered after Docker so the marker means
      # "ready", not just "booted".
      printf '%s\n' \
        '[Unit]' \
        'Description=Nexus-Stack boot readiness marker' \
        'After=docker.service' \
        'Requires=docker.service' \
        '' \
        '[Service]' \
        'Type=oneshot' \
        'ExecStart=/bin/touch /run/nexus-setup-complete' \
        'RemainAfterExit=yes' \
        '' \
        '[Install]' \
        'WantedBy=multi-user.target' \
        > /etc/systemd/system/nexus-ready.service
      systemctl daemon-reload
      # --now because multi-user.target has usually been reached by the
      # time cloud-init gets here, so `enable` alone would not start it
      # on this first boot.
      systemctl enable --now nexus-ready.service

      # This disk is now provisioned — future boots take the light path.
      touch /opt/docker-server/.image-provisioned

      # Legacy marker, kept so the existing spin-up.yml readiness gate
      # is unchanged for fresh servers.
      touch /opt/docker-server/.setup-complete
    else
      # ----- Light path: restored from a snapshot, everything is here -----

      # The target server type may have a larger disk than the one the
      # snapshot was taken from. Hetzner only guarantees >= , so grow
      # into whatever we got. Best-effort: a wrong device name or a
      # missing growpart must not fail the boot.
      growpart /dev/sda 1 || true
      resize2fs /dev/sda1 || true

      # Docker is installed and enabled on this disk, but do not assume
      # systemd already got there.
      systemctl is-active --quiet docker || systemctl start docker

      # app-network is an external network every stack joins. It lives
      # in Docker's state on disk, so it normally survives — recreate
      # only if it somehow did not.
      docker network inspect app-network >/dev/null 2>&1 || docker network create app-network

      # nexus-ready.service is enabled on this disk and systemd will
      # already have run it during boot. Re-assert it anyway: it is
      # ordered Requires=docker.service, so if Docker happened to be
      # down earlier in this boot the unit failed and the marker never
      # appeared — and we have just started Docker above. Starting an
      # already-active RemainAfterExit oneshot is a no-op.
      systemctl start nexus-ready.service
    fi
  EOT

  # image / user_data / server_type / location are create-only.
  #
  # Without this, a spin-up against a running server could destroy it:
  # select-capacity rewrites server_type/location on every run, and a
  # changed user_data or image would do the same. All four are ForceNew
  # on hcloud_server, so tofu would plan a REPLACEMENT of the live server
  # and take every stack's data with it — a silent data-loss path rather
  # than a diff someone notices.
  #
  # This costs nothing operationally: the documented resize flow
  # (docs/admin-guides/server-resize.md) is teardown -> set SERVER_TYPE
  # -> spin-up, so the server is always created fresh with the new
  # values rather than updated in place.
  lifecycle {
    ignore_changes = [image, user_data, server_type, location]
  }
}

# =============================================================================
# Persistent Volume Attachment — REMOVED in RFC 0001 cutover.
# The hcloud_volume_attachment that lived here mounted the per-tenant
# data volume at /mnt/nexus-data/. Replaced by R2-backed snapshots
# (see tofu/control-plane/main.tf for the full rationale).
# =============================================================================

# =============================================================================
# Cloudflare Tunnel
# =============================================================================

resource "random_bytes" "tunnel_secret" {
  length = 32
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "main" {
  account_id = var.cloudflare_account_id
  name       = local.resource_prefix
  secret     = random_bytes.tunnel_secret.base64

  # A new secret replaces the tunnel, and the server's only way in with it.
  # A tunnel that exists keeps its secret; the next teardown renews both.
  lifecycle {
    ignore_changes = [secret]
  }
}

# Filter enabled services
locals {
  enabled_services = {
    for key, service in var.services :
    key => service if service.enabled
  }

  # Filter services that have a subdomain (exclude internal-only services like PostgreSQL)
  enabled_services_with_subdomain = {
    for key, service in local.enabled_services :
    key => service if can(service.subdomain) && service.subdomain != null && service.subdomain != ""
  }

  # Filter services that need Cloudflare Access protection (non-public only)
  # Public services (e.g., git-proxy) get DNS + Tunnel but NO Access Application
  # Cloudflare Access is default-deny: an Application without Allow policy blocks everything
  private_services_with_subdomain = {
    for key, service in local.enabled_services_with_subdomain :
    key => service if try(service.public, false) == false
  }
}

# Tunnel configuration - dynamic based on services
resource "cloudflare_zero_trust_tunnel_cloudflared_config" "main" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.main.id

  config {
    # SSH access
    ingress_rule {
      hostname = "ssh.${var.domain}"
      service  = "ssh://localhost:22"
    }

    # Dynamic service ingress rules
    dynamic "ingress_rule" {
      for_each = local.enabled_services_with_subdomain
      content {
        hostname = "${ingress_rule.value.subdomain}.${var.domain}"
        service  = "http://localhost:${ingress_rule.value.port}"

        # Some dev servers refuse a Host header that is not their own
        # origin — vite does since the 5.4.12 DNS-rebinding fix, and it
        # answers with "Blocked request. This host is not allowed."
        # rather than the page. Evidence is the case that surfaced it:
        # its vite is 5.4.21, which supports `server.allowedHosts`, but
        # Evidence regenerates .evidence/template/vite.config.js on every
        # start and exposes no hook to inject into it, and that vite build
        # carries no environment escape (__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS
        # is Vite 6+). Rewriting the header upstream is the only fix that
        # does not depend on the internals of an unpinned image.
        dynamic "origin_request" {
          for_each = try(ingress_rule.value.strict_host_check, false) ? [1] : []
          content {
            http_host_header = "localhost:${ingress_rule.value.port}"
          }
        }
      }
    }

    # Catch-all rule (required)
    ingress_rule {
      service = "http_status:404"
    }
  }
}

# =============================================================================
# DNS Records
# =============================================================================

resource "cloudflare_record" "ssh" {
  zone_id = var.cloudflare_zone_id
  name    = "ssh"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.main.id}.cfargotunnel.com"
  type    = "CNAME"
  proxied = true
  ttl     = 1
}

# Dynamic DNS records for all enabled services
# Depends on tunnel config to ensure traffic can be routed before DNS points to tunnel
resource "cloudflare_record" "services" {
  for_each   = local.enabled_services_with_subdomain
  depends_on = [cloudflare_zero_trust_tunnel_cloudflared_config.main]

  zone_id = var.cloudflare_zone_id
  name    = each.value.subdomain
  content = "${cloudflare_zero_trust_tunnel_cloudflared.main.id}.cfargotunnel.com"
  type    = "CNAME"
  proxied = true
  ttl     = 1
}

# =============================================================================
# DNS A Records for External TCP Access
# =============================================================================
# These records point directly to the server IP (proxied = false)
# so external clients can connect via TCP (Kafka, PostgreSQL)

locals {
  firewall_dns_records = {
    for key, rule in var.firewall_rules :
    key => rule if rule.dns_record != ""
  }
}

resource "cloudflare_record" "firewall_tcp" {
  for_each = var.ipv6_only ? {} : local.firewall_dns_records

  zone_id = var.cloudflare_zone_id
  name    = each.value.dns_record
  content = hcloud_server.main.ipv4_address
  type    = "A"
  proxied = false
  ttl     = 300
}

# =============================================================================
# Cloudflare Access (Zero Trust)
# =============================================================================

# SSH Access Application
resource "cloudflare_zero_trust_access_application" "ssh" {
  zone_id          = var.cloudflare_zone_id
  name             = "${local.resource_prefix} SSH"
  domain           = "ssh.${var.domain}"
  type             = "ssh"
  session_duration = "1h"
}

# SSH Access Policy (Email OTP)
resource "cloudflare_zero_trust_access_policy" "ssh_email" {
  zone_id        = var.cloudflare_zone_id
  application_id = cloudflare_zero_trust_access_application.ssh.id
  name           = "Email SSH Access"
  precedence     = 1
  decision       = "allow"

  include {
    email = [var.admin_email]
  }
}

resource "cloudflare_zero_trust_access_short_lived_certificate" "ssh" {
  zone_id        = var.cloudflare_zone_id
  application_id = cloudflare_zero_trust_access_application.ssh.id
}

# SSH Service Token for headless/CI authentication (no browser required)
resource "cloudflare_zero_trust_access_service_token" "ssh" {
  account_id = var.cloudflare_account_id
  name       = "${local.resource_prefix}-ssh-token"
  duration   = "forever"
}

# Allow Service Token to access SSH
resource "cloudflare_zero_trust_access_policy" "ssh_service_token" {
  zone_id        = var.cloudflare_zone_id
  application_id = cloudflare_zero_trust_access_application.ssh.id
  name           = "Service Token SSH Access"
  precedence     = 2
  decision       = "non_identity"

  include {
    service_token = [cloudflare_zero_trust_access_service_token.ssh.id]
  }
}

# Infisical Service Token for Control Plane API (server-to-server, no browser required)
# Only created when Infisical is in the enabled private services
resource "cloudflare_zero_trust_access_service_token" "infisical" {
  count      = contains(keys(local.private_services_with_subdomain), "infisical") ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "${local.resource_prefix}-infisical-token"
  duration   = "forever"
}

# Allow Service Token to access Infisical
resource "cloudflare_zero_trust_access_policy" "infisical_service_token" {
  count          = contains(keys(local.private_services_with_subdomain), "infisical") ? 1 : 0
  zone_id        = var.cloudflare_zone_id
  application_id = cloudflare_zero_trust_access_application.services["infisical"].id
  name           = "Service Token Infisical Access"
  precedence     = 2
  decision       = "non_identity"

  include {
    service_token = [cloudflare_zero_trust_access_service_token.infisical[0].id]
  }
}

# Forgejo Service Token for an external management plane (Nexus-Conductor).
#
# Opt-in via var.enable_forgejo_service_token, and gated a second time on
# the Access application actually existing: `services["forgejo"]` is only
# present while Forgejo is enabled and non-public, and referencing a
# missing key fails the plan rather than the apply. The condition lives in
# a local because the token and its policy must agree — drifting apart
# would leave a token nothing accepts, or a policy naming nothing.
locals {
  forgejo_service_token_count = (
    var.enable_forgejo_service_token
    && contains(keys(local.private_services_with_subdomain), "forgejo")
  ) ? 1 : 0
}

resource "cloudflare_zero_trust_access_service_token" "forgejo" {
  count      = local.forgejo_service_token_count
  account_id = var.cloudflare_account_id
  name       = "${local.resource_prefix}-forgejo-token"
  duration   = "forever"
}

# Allow the service token to reach Forgejo. `non_identity` is what makes
# this a server-to-server path: the email policy at precedence 1 stays
# untouched, so browser access is unchanged.
resource "cloudflare_zero_trust_access_policy" "forgejo_service_token" {
  count          = local.forgejo_service_token_count
  zone_id        = var.cloudflare_zone_id
  application_id = cloudflare_zero_trust_access_application.services["forgejo"].id
  name           = "Service Token Forgejo Access"
  precedence     = 2
  decision       = "non_identity"

  include {
    service_token = [cloudflare_zero_trust_access_service_token.forgejo[0].id]
  }
}

# Dynamic Access Applications for private services only
# Public services (e.g., git-proxy) are excluded - they handle auth at the application level
resource "cloudflare_zero_trust_access_application" "services" {
  for_each = local.private_services_with_subdomain

  zone_id = var.cloudflare_zone_id
  name    = "${local.resource_prefix} ${title(each.key)}"
  domain  = "${each.value.subdomain}.${var.domain}"
  type    = "self_hosted"
  # Wetty uses shorter session duration (1h) for enhanced security
  # Other services use 24h for better user experience
  session_duration  = each.key == "wetty" ? "1h" : "24h"
  skip_interstitial = true

  # Mark the CF_Authorization session cookie HttpOnly, as the Control
  # Plane's app already does. A stack's own frontend can then neither
  # read nor delete it. Flowise's sign-in clears every cookie it can see
  # with document.cookie; without this it removed the Access session,
  # Access answered the login POST with a cross-origin redirect, and the
  # page went blank. Nothing here reads the cookie from JavaScript.
  http_only_cookie_attribute = true
}

# Dynamic Access Policies for private services (Email OTP)
resource "cloudflare_zero_trust_access_policy" "services_email" {
  for_each = local.private_services_with_subdomain

  zone_id        = var.cloudflare_zone_id
  application_id = cloudflare_zero_trust_access_application.services[each.key].id
  name           = "Email Access to ${title(each.key)}"
  precedence     = 1
  decision       = "allow"

  include {
    email = local.allowed_emails
  }
}
