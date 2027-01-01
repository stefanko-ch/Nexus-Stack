# Exact version: code-server is a `proven` stack (docs/concepts/stacks.md),
# and `latest` handed every fresh server whatever upstream had published
# that day. 4.143.1 is what `latest` resolved to when this was pinned.
FROM codercom/code-server:4.143.1

USER root

# System packages:
# - python3 / python3-venv / python3-pip: required for the nexus-venv (dbt) below
# - postgresql-client: psql CLI for testing dbt-postgres adapter connections
#   against the Nexus-Stack postgres stack (no postgres SERVER here — that's
#   a separate stack)
# - curl, ca-certificates, unzip: needed for the uv, DuckDB CLI and
#   Databricks CLI downloads
# - git: re-asserted (already in the base image, harmless if redundant)
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      python3 python3-venv python3-pip \
      postgresql-client \
      curl ca-certificates unzip git && \
    rm -rf /var/lib/apt/lists/*

# Install uv (fast Python package manager) - pinned version
RUN curl -LsSf https://astral.sh/uv/0.6.12/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh

# Install DuckDB CLI, pinned, multi-arch.
# Pattern mirrors stefanko-ch/dbt_codespace_demo's devcontainer Dockerfile.
#
# Pinned rather than `releases/latest`: DuckDB 2.0.0 (2026-10-21) renamed
# its release assets from `duckdb_cli-linux-amd64.zip` to
# `duckdb-cli-linux-amd64.tar.gz` (and `aarch64` to `arm64`), so the
# unpinned URL started returning 404 and every code-server build failed.
# A pin also keeps the CLI version stable across a course. 2.0 is the
# first version that can attach to the DuckDB stack's Quack server.
# Bump DUCKDB_CLI_VERSION deliberately, and check the asset names when
# you do.
ARG DUCKDB_CLI_VERSION=v2.0.0
RUN ARCH="$(uname -m)" && \
    case "$ARCH" in \
      x86_64)        CLI_ARCH=amd64 ;; \
      aarch64|arm64) CLI_ARCH=arm64 ;; \
      *) echo "Unsupported arch $ARCH for DuckDB CLI" && exit 1 ;; \
    esac && \
    curl -fsSL "https://github.com/duckdb/duckdb/releases/download/${DUCKDB_CLI_VERSION}/duckdb-cli-linux-${CLI_ARCH}.tar.gz" -o /tmp/duckdb.tar.gz && \
    tar -xzf /tmp/duckdb.tar.gz -C /usr/local/bin duckdb && \
    rm /tmp/duckdb.tar.gz && \
    chmod +x /usr/local/bin/duckdb && \
    duckdb --version

# Install the Databricks CLI, pinned, multi-arch: `databricks bundle deploy`
# takes a repository from here to a Databricks workspace.
#
# The release archive rather than Databricks' install.sh, which takes no
# checksum. The two sums are the `linux_amd64.tar.gz` and
# `linux_arm64.tar.gz` lines of the release's SHA256SUMS file; change them
# together with the version. A transfer that stalls for a minute is given up
# and tried again, so that it cannot block the build.
#
# No credentials here. A user signs in from the terminal, and the login
# lands in the persistent home.
ARG DATABRICKS_CLI_VERSION=1.34.0
RUN ARCH="$(uname -m)" && \
    case "$ARCH" in \
      x86_64) \
        CLI_ARCH=amd64; \
        CLI_SHA256=1a3b54c354f410d87753b0b6e89619c8c263304d149fe56ba549a81395eec6cf ;; \
      aarch64|arm64) \
        CLI_ARCH=arm64; \
        CLI_SHA256=a98646b8eabb6f1829360d5843100a85c7e54a68337b9da84f2dc3732ee92f2a ;; \
      *) echo "Unsupported arch $ARCH for the Databricks CLI" && exit 1 ;; \
    esac && \
    curl -fsSL --connect-timeout 20 --speed-limit 1024 --speed-time 60 --retry 3 \
      "https://github.com/databricks/cli/releases/download/v${DATABRICKS_CLI_VERSION}/databricks_cli_${DATABRICKS_CLI_VERSION}_linux_${CLI_ARCH}.tar.gz" -o /tmp/databricks.tar.gz && \
    echo "${CLI_SHA256}  /tmp/databricks.tar.gz" | sha256sum -c - && \
    tar -xzf /tmp/databricks.tar.gz -C /usr/local/bin --no-same-owner databricks && \
    rm /tmp/databricks.tar.gz && \
    databricks --version

# Create nexus-venv with dbt + notebook tooling pre-installed.
#
# LOCATION: /opt/nexus-venv (NOT /home/coder/.nexus-venv).
# Rationale: docker-compose.yml mounts the persistent home (/mnt/nexus-data/code-server/home:/home/coder), which
# means anything baked into the image at /home/coder/<X> is MASKED by the
# volume on every container start. Existing volumes never see new venv
# content from a rebuilt image; users only ever get whatever the volume
# was first-initialised with. Putting the venv at /opt/nexus-venv —
# outside the volume mount — guarantees every rebuild's venv is the one
# students see, regardless of when the persistent home was first
# created.
#
# Every package PINNED, transitive ones included, in requirements.txt
# (compiled from requirements.in). Unpinned, a rebuild in the middle of a
# course pulled whatever PyPI held that day — a new dbt minor could change
# behaviour between two lessons. Bump deliberately by recompiling; the
# command is in the file's header.
#
# dbt stack — adapters chosen to match the data-services Nexus-Stack
# ships as stacks (so students can model against any of them without
# leaving the platform):
# - dbt-core: the dbt engine
# - dbt-postgres: adapter for the Nexus-Stack postgres stack
# - dbt-duckdb: adapter for local-file DuckDB targets
# - dbt-clickhouse: adapter for the Nexus-Stack clickhouse stack
#   (official clickhouse/clickhouse-server image)
# - dbt-spark: installed for users who connect to an EXTERNAL Spark
#   cluster (Thrift / ODBC / session modes). NOT pre-wired to the
#   Nexus-Stack spark stack: that stack exposes Spark Connect
#   (sc://spark-connect:15002, used by PySpark/Marimo), but dbt-spark
#   does not support Spark Connect. The stack also doesn't run a Hive
#   Thrift Server, and this image deliberately omits local PySpark/JDK,
#   so 'session' mode needs extra setup too. There is no out-of-the-
#   box dbt path to data that lives only on the Nexus-Stack Spark
#   stack — for SQL workloads against other in-stack data (postgres,
#   clickhouse, DuckDB files), use the matching adapter directly.
# - dbt-trino: adapter for the Nexus-Stack trino stack (official
#   trinodb/trino image; catalogs: clickhouse + postgresql)
# - dbt-databricks: adapter only. The Nexus-Stack Databricks
#   integration (Control-Plane KV + /api/databricks-sync) pushes
#   Infisical secrets INTO a Databricks scope — it does NOT inject
#   databricks_host/token into code-server (or any local stack). To
#   use dbt-databricks here, save host + token in the Control Plane's
#   Databricks page, then add them to ~/.dbt/profiles.yml manually
#   (copy from the Control Plane's KV view).
#
# Intentionally NOT installed (operators who need them can layer into
# a per-project venv):
# - dbt-bigquery / dbt-snowflake / dbt-redshift: cloud-only, no
#   Nexus-Stack equivalent
# - dbt-fabric / dbt-sqlserver: Azure / Microsoft, out of scope for a
#   self-hosted classroom
# - dbt-athena: AWS-specific, out of scope
#
# Notebook tooling (layered into the same venv so dbt models can be
# inspected from in-notebook SQL cells without env-switching):
# - jupyterlab: full JupyterLab UI (the `jupyter lab` CLI)
# - jupysql: SQL magic cells (%sql, %%sql) against any adapter
# - polars / plotly: fast dataframes + visualisation
# - duckdb: Python bindings (separate from the CLI binary above)
#
# overrides.txt forces the few versions a dependency's own metadata
# forbids (each with its reason in that file). The install needs it as
# well as the compile: without it uv refuses requirements.txt as
# unsatisfiable.
COPY requirements.txt /tmp/nexus-venv-requirements.txt
COPY overrides.txt /tmp/nexus-venv-overrides.txt
RUN uv venv /opt/nexus-venv && \
    uv pip install --python /opt/nexus-venv/bin/python --no-cache-dir \
      --override /tmp/nexus-venv-overrides.txt \
      -r /tmp/nexus-venv-requirements.txt && \
    rm /tmp/nexus-venv-requirements.txt /tmp/nexus-venv-overrides.txt && \
    chown -R coder:coder /opt/nexus-venv

# Nexus-venv auto-activation: handled at container-start time by the
# compose entrypoint (appends the activate-block to ~/.bashrc if not
# already present). Cannot use /etc/bash.bashrc here because
# code-server launches its xterm with 'bash --init-file ...' — bash
# skips /etc/bash.bashrc when given --init-file, and the init-file
# (VS Code's shellIntegration-bash.sh) sources ~/.bashrc, not
# /etc/bash.bashrc. The PR #580 strategy of writing to
# /etc/bash.bashrc never actually triggered in code-server terminals.
#
# ~/.bashrc lives in the volume mount (the persistent home (/mnt/nexus-data/code-server/home:/home/coder)),
# so the activate-block has to be APPENDED at container-start time
# rather than baked into the image. The entrypoint guard
# ('grep -q ... || append') makes it idempotent across restarts.

# Pre-stage VS Code extensions for seeding into a fresh
# persistent home.
#
# LOCATION: /opt/code-server-extensions (NOT /home/coder/.local/share/code-server/extensions).
# Same rationale as /opt/nexus-venv above: docker-compose mounts
# the persistent home (/mnt/nexus-data/code-server/home:/home/coder), so anything baked directly into
# /home/coder/<X> is MASKED by the volume on every container start.
#
# Strategy: bake the extensions into /opt/ at image-build time,
# then have the compose entrypoint copy them into the default user
# extension dir (~/.local/share/code-server/extensions/) when BOTH
# (a) the user dir is empty AND (b) /opt/ has content. After a
# successful seed, the user dir is the authoritative location for
# both baked AND user-installed extensions:
#
# - Both kinds live in the volume → user installs are persisted
#   across container recreate and image rebuilds.
# - code-server runs WITHOUT --extensions-dir, so the default
#   directory is used (no read/write split).
# - Volumes with user-installed extensions are never re-seeded
#   (the empty-check skips the copy) — preserves user state across
#   image rebuilds.
# - Volumes with an empty user dir (no installs yet) DO get the
#   seed when /opt/ has content. So if /opt/ is empty today (#593
#   state) and a future image adds a baked extension, deployments
#   that haven't installed anything yet pick it up automatically;
#   deployments that already have extensions in the volume don't.
#   That's a deliberate trade-off: protect user state, but stay
#   permissive for genuinely-empty volumes so a future baked
#   extension reaches vanilla deployments.
#
# No extensions are currently baked. The infrastructure is kept so
# adding one later is a single line after the USER coder switch below:
#   RUN code-server --extensions-dir /opt/code-server-extensions \
#         --install-extension <id>
# The --extensions-dir flag is mandatory — without it, install-extension
# lands the extension in the default ~/.local/share/code-server/extensions/
# which gets masked by the persistent home mount on container
# start, so the extension disappears on first run. SQLTools + sqltools-driver-pg
# were pre-installed in #588 but removed again: every SQL-Tools-style
# extension (SQLTools, cweijan database-client, …) breaks in the
# code-server-through-CF-Tunnel setup. SQLTools' "Add New Connection"
# panel renders blank (coder/code-server#7302, "wontfix" upstream);
# cweijan's query/result page is blank because the extension spins up
# a localhost helper server on :12315 that the browser-side webview
# can't reach without remote-port-forwarding (cweijan #373, also
# unfixed). Students who need a SQL GUI use pgAdmin or CloudBeaver
# (separate stacks with proper web UIs) instead.
RUN mkdir -p /opt/code-server-extensions && \
    chown -R coder:coder /opt/code-server-extensions

# Migration scripts called from the compose entrypoint. Currently
# only the one-time #593 sqltools-settings cleanup (atomic temp-file +
# rename rewrite of settings.json to strip leftover credential keys).
# Kept in /opt/ — outside the persistent home mount that
# masks /home/coder/ — so the script is reachable on every container
# start regardless of volume state.
COPY scripts/ /opt/code-server-scripts/
RUN chmod -R a+r /opt/code-server-scripts

USER coder

# Keep uv-tool's local bin on PATH for any user-level uv-tool installs
# they may do later (the venv at /opt/nexus-venv prepends its own bin
# at activation time, so it wins over this PATH entry).
ENV PATH="/home/coder/.local/bin:${PATH}"
