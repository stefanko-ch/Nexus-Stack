---
title: "code-server"
---

## code-server

![code-server](https://img.shields.io/badge/code--server-007ACC?logo=visualstudiocode&logoColor=white)

> **Tier: proven** — promised to work on every release, across a teardown and restore, and fixed first. See [what each tier promises](../concepts/stacks.md#what-each-tier-promises).

**VS Code in the browser, pre-loaded with dbt + DuckDB**

Run VS Code on a remote server and access it through the browser. Provides a consistent development environment accessible from any device. Features include:
- Full VS Code experience in the browser
- Extension marketplace support
- Integrated terminal
- Git integration
- Multi-language support
- **dbt (multi-adapter) + JupyterLab pre-installed** in the auto-activated venv at `/opt/nexus-venv`, with the **`duckdb` and `databricks` CLIs and the `psql` client available system-wide** (apt/binary, not in the venv). No Postgres SERVER — that's a separate Nexus-Stack stack. See "Pre-installed data tooling" below for the full matrix.

| Setting | Value |
|---------|-------|
| Default Port | `8100` |
| Suggested Subdomain | `code` |
| Public Access | No (development environment) |
| Website | [coder.com](https://coder.com) |
| Source | [GitHub](https://github.com/coder/code-server) |

### Usage

1. Enable the code-server service in the Control Plane
2. Access `https://code.YOUR_DOMAIN`
3. Authentication is handled by Cloudflare Access (no additional password)
4. The whole home directory, `/home/coder`, is bind-mounted from `/mnt/nexus-data/code-server/home` on the host. A teardown copies it to R2 and the next spin-up restores it, so settings, installed extensions and files outside the workspace repo survive along with the repo clone

### Infisical secrets

Secrets stored in Infisical are auto-synced into the code-server container's env on every spin-up (issue #496). Reference them in scripts / dbt profiles / notebook cells exactly as named in Infisical — no manual export step needed:

```bash
# In code-server's terminal — presence check (never echo a secret value,
# scrollback/copy-paste leakage):
[ -n "$POSTGRES_PASSWORD" ] && echo "POSTGRES_PASSWORD is set"

# psql: libpq reads PGPASSWORD (not POSTGRES_PASSWORD), so either
# pass the value inline for one command…
PGPASSWORD="$POSTGRES_PASSWORD" psql -h postgres -U nexus-postgres -d postgres

# …or export it once per session for repeated invocations.
export PGPASSWORD="$POSTGRES_PASSWORD"
psql -h postgres -U nexus-postgres -d postgres
```

```python
# In a Python file or Jupyter cell:
import os
pg_password = os.environ["POSTGRES_PASSWORD"]
r2_key = os.environ["R2_ACCESS_KEY"]
```

```yaml
# In ~/.dbt/profiles.yml:
my_postgres:
  target: dev
  outputs:
    dev:
      type: postgres
      host: postgres
      port: 5432
      user: nexus-postgres
      password: "{{ env_var('POSTGRES_PASSWORD') }}"
      dbname: postgres
      schema: dbt_dev
      threads: 4
```

The sync writes to a dedicated `.infisical.env` file (not `.env`) so secret keys can't accidentally collide with Compose's `${VAR}` interpolation. Multi-line values (e.g. PEM keys) are skipped with a warning — they need a different transport mechanism (mount-as-file). Re-running spin-up after editing a secret in Infisical refreshes the value automatically; code-server restarts to pick up the new env.

**Not covered by this sync:** Databricks credentials (`databricks_host` / `databricks_token`) live in Cloudflare KV via the Control Plane's Databricks page, not in Infisical — see the Databricks caveat under "Pre-installed data tooling" below for the manual steps to wire them into `~/.dbt/profiles.yml`, and [Deploy to Databricks](#deploy-to-databricks) for signing in with the CLI.

### Pre-installed VS Code extensions

None at the moment. The image stages an empty `/opt/code-server-extensions/` directory and the entrypoint copies its contents into `~/.local/share/code-server/extensions/` on first start. Adding a baked extension is a single line in the Dockerfile after the `USER coder` switch:

```dockerfile
RUN code-server --extensions-dir /opt/code-server-extensions --install-extension <id>
```

The `--extensions-dir` flag is mandatory — without it, `code-server --install-extension` lands the extension in the default `~/.local/share/code-server/extensions/`, which gets masked by the volume mount at runtime and disappears on first container start. With the flag, the extension is baked into `/opt/` and the entrypoint copies it into the volume on first start.

> **Why no SQL-Tools-style extension is baked:** SQLTools (`mtxr.sqltools`) and cweijan's Database Client (`cweijan.vscode-database-client2`) both break in the code-server-through-CF-Tunnel setup. SQLTools' "Add New Connection" panel renders blank ([coder/code-server#7302](https://github.com/coder/code-server/issues/7302), upstream "wontfix"); cweijan's query/result page is blank because the extension spins up a localhost helper server on port 12315 that the browser-side webview can't reach without remote-port-forwarding ([cweijan/vscode-database-client#373](https://github.com/cweijan/vscode-database-client/issues/373), also unfixed). Both are structural — any webview that needs to fetch from a container-local helper port fails the same way in a browser-served IDE. For SQL exploration use the dedicated stacks instead — **pgAdmin** for Postgres-only, **CloudBeaver** for multi-DB (Postgres, ClickHouse, MySQL, …). Both are real web UIs and don't need a code-server detour.

**How baked extensions reach the running container:** on first container start (when the user extension dir is empty AND `/opt/code-server-extensions/` has content), the entrypoint copies the baked extensions from `/opt/` into the user dir. With `/opt/` currently empty there's nothing to seed and the copy is skipped silently (no log line). After the initial seed (or once a future baked extension is added), the user dir is the authoritative location for both baked AND user-installed extensions, so anything a student installs via the UI persists across container recreate and image rebuilds (the user dir is in the `code-server-data` volume).

> **Behavior on a fresh baked extension being added later:** the seed gate fires whenever the user extension dir is empty AND `/opt/` has content. So:
>
> - Volumes that ALREADY had baked extensions (from the pre-#593 image) — user dir is non-empty → seed gate skipped → new baked extensions do NOT show up. Operator action needed: instruct the student to install via the UI, or wipe the volume.
> - Volumes that have been running since #593 with no extensions installed — user dir is still empty → seed gate fires next start → new baked extensions DO get installed automatically. This is the desired outcome (nothing to overwrite, so the seed is safe).
> - Volumes with user-installed extensions (post-#593) — user dir is non-empty → seed gate skipped → preserves user state.
>
> Net effect: the seed gate protects user-installed extensions but stays permissive for genuinely-empty volumes, so a future baked extension reaches "vanilla" deployments automatically.

### Pre-installed data tooling

The code-server image (`stacks/code-server/Dockerfile`) ships with a Python virtual environment at **`/opt/nexus-venv`** that's auto-activated in every terminal you open. Inspired by [stefanko-ch/dbt_codespace_demo](https://github.com/stefanko-ch/dbt_codespace_demo)'s devcontainer, adapted for Nexus-Stack:

**In the `/opt/nexus-venv` Python venv** (auto-activated in every terminal):

Every package is pinned, dependencies included, in `stacks/code-server/requirements.txt`, compiled from the top-level list in `requirements.in`. code-server is a `proven` stack ([what that promises](../concepts/stacks.md#what-each-tier-promises)), so a rebuild installs exactly these versions; bumping one means recompiling the file (the command is in its header). `overrides.txt` next to it lists the versions forced past a dependency's own declared bound and the packages kept out of the image (`orjson`, which has known vulnerabilities and no fixed release), each with its reason; the compile and the image build both read it.

| Tool | Version | Purpose |
|---|---|---|
| `dbt-core` | `1.12.5` | Data build tool engine |
| `dbt-postgres` | `1.11.0` | Adapter for the Nexus-Stack postgres stack |
| `dbt-duckdb` | `1.11.1` | Adapter for local DuckDB targets |
| `dbt-clickhouse` | `1.10.3` | Adapter for the Nexus-Stack clickhouse stack (official `clickhouse/clickhouse-server` image) |
| `dbt-spark` | `1.10.3` | Adapter for **external** Spark clusters (Thrift / ODBC / session modes). See "Spark caveat" below — not pre-wired to the Nexus-Stack spark stack. |
| `dbt-trino` | `1.11.0` | Adapter for the Nexus-Stack trino stack (official `trinodb/trino` image; catalogs: clickhouse + postgresql) |
| `dbt-databricks` | `1.12.8` | Adapter only — see "Databricks caveat" below. The adapter is installed, but credentials are NOT auto-injected into code-server. |
| `jupyterlab` + `jupysql` | `4.6.4` / `0.11.1` | Notebook UI + SQL magic cells (`%sql`, `%%sql`) |
| `polars` | `2.1.0` | Fast Rust-backed dataframes |
| `plotly` | `7.1.0` | Charting |
| `duckdb` (Python) | `2.0.0` | Python bindings (separate from the CLI binary below) |
| `psycopg[binary]` | `3.3.8` | PostgreSQL driver SQLAlchemy 2.1 uses for a plain `postgresql://` URL (`create_engine`, `pandas.read_sql`, `%sql`). `psycopg2` from `dbt-postgres` stays installed for `postgresql+psycopg2://`. |

**System binaries** (installed via apt / direct download into `/usr/local/bin`, not in the venv):

| Tool | Where | Purpose |
|---|---|---|
| `duckdb` CLI | `/usr/local/bin/duckdb` (pinned, `v2.0.0`; `DUCKDB_CLI_VERSION` in the Dockerfile) | Interactive SQL shell — `duckdb my.db` works from any directory regardless of venv |
| `databricks` CLI | `/usr/local/bin/databricks` (pinned, `v1.34.0`; `DATABRICKS_CLI_VERSION` and two checksums in the Dockerfile) | Deploy a repository to a Databricks workspace — see [Deploy to Databricks](#deploy-to-databricks) |
| `psql` | `postgresql-client` apt package from the base image's Debian suite | PostgreSQL CLI for testing dbt-postgres connections + ad-hoc queries |

**Spark caveat:** `dbt-spark` is installed but the Nexus-Stack `spark` stack is **not** an out-of-the-box dbt-spark target. The Nexus-Stack Spark deployment exposes a Spark master + Spark Connect endpoint (`sc://spark-connect:15002`, consumed by PySpark in Marimo) — but dbt-spark does not support the Spark Connect protocol. There is also no Hive Thrift Server in the spark stack, and this code-server image deliberately omits local PySpark + JDK, so `method: session` needs extra setup. The adapter is there for operators who connect dbt to an **external** Spark cluster with a Thrift / ODBC endpoint they manage themselves. There is no out-of-the-box dbt path to data that lives only on the Nexus-Stack Spark stack — for SQL workloads against other in-stack data sources (postgres, clickhouse, DuckDB files), use the matching adapter directly.

**Databricks caveat:** `dbt-databricks` is installed, but the adapter alone does not give you authenticated access. The Nexus-Stack Databricks integration (Control Plane → Databricks page → KV-stored `databricks_host` + `databricks_token`; `/api/databricks-sync` worker) pushes Infisical secrets *into* a Databricks scope so notebooks running **on** Databricks can read them — it does **not** inject `databricks_host` / `databricks_token` into code-server (or any local stack). To use `dbt-databricks` here, save host + token in the Control Plane's Databricks page, then add them to `~/.dbt/profiles.yml` manually (copy from the Control Plane's KV view).

**Why `/opt/` instead of `~`?** code-server's `docker-compose.yml` mounts the persistent home `/mnt/nexus-data/code-server/home` at `/home/coder`. Anything the image puts at `/home/coder/<X>` is **masked** by that mount on every container start, so a rebuilt image's freshly-installed venv would never reach an existing home — students would be stuck on whatever version was installed when their home was first created. Putting the venv at `/opt/nexus-venv` keeps it outside the mount: every image rebuild guarantees the image's venv reaches every container, fresh or not.

**How the auto-activation is wired:** the activate-line is appended to `~/.bashrc` by the compose entrypoint on container start (idempotent — only adds if not already present). `~/.bashrc` lives in the persistent home, so the line persists across restarts. We can't use `/etc/bash.bashrc` here because code-server launches its xterm with `bash --init-file …` (VS Code's shellIntegration-bash.sh), and bash explicitly skips `/etc/bash.bashrc` when an `--init-file` is given — the init-file sources `~/.bashrc` only.

**Version stability note:** the base image (`codercom/code-server:4.143.1`), every Python package in the venv (`requirements.txt`), the DuckDB CLI and the Databricks CLI are pinned to exact versions, so rebuilding the image mid-semester installs the same tools as before. To upgrade, edit `requirements.in` or the `FROM` line, recompile `requirements.txt`, and test the stack before a course depends on it. The two CLIs have their version in the `Dockerfile`; for the Databricks CLI, change the two checksums next to it as well. System packages from `apt` are not pinned: they follow the base image's Debian 13 security updates.

The venv is **image-baked** at `/opt/nexus-venv` — not in your workspace. So `dbt` works immediately when you open a terminal:

```bash
# In code-server's terminal — venv is already active
(nexus-venv) coder@code-server:~$ dbt --version
Core: 1.12.5
Plugins: postgres 1.x, duckdb 1.x, clickhouse 1.x, spark 1.x, trino 1.x, databricks 1.x

(nexus-venv) coder@code-server:~$ duckdb
v2.0.0 ...
D
```

If you want a per-project venv (e.g. for additional deps), create your own next to your dbt project — students typically just use the pre-installed `/opt/nexus-venv` for class material.

Not pre-installed (intentionally):
- `dbt-metabase` — Metabase runs as a separate Nexus-Stack stack and serves dashboards; the `dbt-metabase` package is a *separate* tool that pushes dbt model docs/exposures into Metabase. Add it to a per-project venv if you want that sync.
- `dbt-bigquery` / `dbt-snowflake` / `dbt-redshift` — cloud-only, no Nexus-Stack equivalent.
- `dbt-fabric` / `dbt-sqlserver` — Azure / Microsoft Stack, out of scope for a self-hosted classroom.
- `dbt-athena` — AWS-specific.
- `pyspark` + JDK — large (~300 MB combined); deliberately not in this image. dbt-spark's `session` mode needs them; if you want dbt-spark against a local-process Spark, add to a per-project venv (and apt-install a JDK). For PySpark notebook workflows, the Marimo + Jupyter stacks already provide Spark Connect plumbing (sc://spark-connect:15002) and are the recommended path.

### Deploy to Databricks

The `databricks` CLI deploys a repository from code-server to your own Databricks workspace as a Declarative Automation Bundle (formerly Databricks Asset Bundle): notebooks, Python files, jobs and pipelines, described in a `databricks.yml` at the top of the repository.

**1. Sign in, once.** With a personal access token from your workspace ([how to create one](../user-guides/integrations.md)):

```bash
databricks configure --host https://dbc-xxxxx.cloud.databricks.com
```

The command asks for the token. Type it there, not on the command line, where it would end up in the shell history.

Without a token, a device code works if your workspace allows it (Databricks marks this login as Beta):

```bash
databricks auth login --host https://dbc-xxxxx.cloud.databricks.com --use-device-code
```

It prints an address and a code. Open the address in your own browser, enter the code, and type the confirmation code you get back into the terminal. Do not leave out `--use-device-code`: the normal login sends the browser to `localhost`, which is your computer and not code-server.

`databricks current-user me` shows whether the login works.

Signed in to more than one workspace? Each login is a profile, and the first one stays the default. A bundle that names no workspace is deployed with the default profile, so choose the right one first: `databricks auth switch --profile <name>` changes the default, and `--profile <name>` on a command applies to that command only. `databricks auth profiles` lists them.

**2. Deploy.** In the folder that holds `databricks.yml`:

```bash
databricks bundle validate
databricks bundle deploy
databricks bundle run <job-name>
```

No bundle yet? `databricks bundle init` creates one from a template. `databricks bundle destroy` removes what a bundle deployed.

**Where the login is kept:** in the home directory, in `~/.databrickscfg` and `~/.databricks/`. The home directory is copied to R2 at teardown and restored at the next spin-up, so the login comes back with it, and the token is part of that copy. Give the token a short lifetime, and revoke it in Databricks when you no longer need it.

The Databricks page of the Control Plane is separate from this: it copies your Infisical secrets into a Databricks secret scope and does not sign in the CLI.
