---
title: "Marimo"
---

## Marimo

![Marimo](https://img.shields.io/badge/Marimo-1C1C1C?logo=python&logoColor=white)

> **Tier: proven** — promised to work on every release, across a teardown and restore, and fixed first. See [what each tier promises](../concepts/stacks.md#what-each-tier-promises).

**Reactive Python notebook with SQL + Spark Connect support**

Marimo is a reactive Python notebook that's reproducible, git-friendly, and deployable as apps. Features include:
- Reactive execution — cells auto-update when dependencies change
- Git-friendly — notebooks stored as pure Python files (no JSON, no merge hell)
- SQL support — built-in DuckDB for local analysis, Spark SQL in SQL cells for cluster work
- Spark Connect pre-wired — talk to the cluster via `sc://spark-connect:15002`, no JDK or full pyspark in the client
- Interactive UI elements — sliders, buttons, tables
- Deploy as web apps or scripts
- No hidden state — what you see is what you run

| Setting | Value |
|---------|-------|
| Default Port | `2718` |
| Suggested Subdomain | `marimo` |
| Public Access | No (contains notebooks/code) |
| Image | `nexus-marimo:0.23.4-sql-spark` (custom, see `stacks/marimo/Dockerfile`; built `FROM ghcr.io/marimo-team/marimo:0.23.4-sql`) |
| Website | [marimo.io](https://marimo.io) |
| Source | [GitHub](https://github.com/marimo-team/marimo) |

## Spark Integration (Spark Connect)

When the Spark stack is also enabled, Marimo can run PySpark workloads against the cluster via the Spark Connect endpoint. Topology:

```text
Marimo container (Python 3.13, no JDK)
   │ pyspark[connect] + Arrow + gRPC
   ▼ sc://spark-connect:15002
spark-connect container (driver-JVM)
   │ spark://spark-master:7077
   ▼
spark-master + spark-worker (executors)
```

The Marimo container is a thin gRPC client — the driver-JVM lives in the dedicated `spark-connect` service. This means **1 GiB memory is plenty for Marimo**, even for jobs that move large DataFrames; the heavy work happens server-side and only Arrow batches stream back.

### Quickstart

Notebooks live in `/app/notebooks`, bind-mounted from `/mnt/nexus-data/marimo/notebooks` on the host. A teardown copies it to R2 and the next spin-up restores it, so edits survive even when they were never pushed.

Eight seed notebooks ship under `nexus_seeds/marimo/` and land in `/app/notebooks/<repo>/` on **first** Marimo container launch. The seeds live in the Forgejo workspace repo, and Marimo's entrypoint runs the `git clone` when `FORGEJO_REPO_URL` is set in its env — see [`stacks/marimo/docker-compose.yml`](../../stacks/marimo/docker-compose.yml). On a Marimo-only install without Forgejo you'll see an empty `/app/notebooks/` directory and need to author your own notebooks via the UI. With Forgejo enabled, open from `https://marimo.<your-domain>` and hit **Run all** on whichever seed matches what you're trying to learn:

> **Upgrade note:** Marimo's entrypoint only clones the workspace repo when `/app/notebooks/<repo>/.git` is **absent** ([`stacks/marimo/docker-compose.yml`](../../stacks/marimo/docker-compose.yml)). On an existing workspace where Marimo was already running before a new seed shipped, `gh workflow run spin-up.yml` won't pull the new file in automatically — the repo dir already exists. Either run `git pull` from inside the Marimo notebook UI's terminal, or delete the repo directory under `/mnt/nexus-data/marimo/notebooks/` on the host and let the next launch clone it again (loses any local notebook edits). The new seeds DO appear in fresh stack deployments.


- **`Getting_Started_PySpark.py`** — minimal "spin up a SparkSession via Spark Connect, run a job, render results" walkthrough. Start here.
- **`Getting_Started_SparkSQL.py`** — Spark SQL in marimo's SQL cells, the counterpart of `%sql` in Databricks: from a DataFrame to a SQL cell and back, a query that follows a slider, and statements other than `SELECT`. Requires the Spark stack enabled.
- **`Getting_Started_DuckDB.py`** — DuckDB walkthrough that doesn't need the Spark stack at all: in-memory queries, `range()` synthetic data, remote parquet over `httpfs`, aggregate + window functions, Polars/Pandas/PyArrow conversion, and Marimo's native `mo.sql()` reactive cell. Useful as a single-node analytics baseline before reaching for Spark.
- **`Getting_Started_PostgREST.py`** — REST-API walkthrough over the shared `postgres` stack via the PostgREST stack: list / filter / order / paginate / POST / PATCH / DELETE / OpenAPI. Stdlib-only (`urllib.request`), hits the internal `http://postgrest:3000` so no Cloudflare Access detour. Requires the PostgREST stack enabled.
- **`Getting_Started_Unity_Catalog.py`** — Delta tables on Unity Catalog through Spark: create a schema, create a table, insert, read back, then work with volumes over the REST API. Also documents what the catalogue genuinely cannot do yet, so the empty Functions and Models tabs don't read as a broken deployment. Requires the Unity Catalog and Spark stacks enabled.
- **`Getting_Started_Lakekeeper.py`** — Iceberg tables on the Lakekeeper catalogue via PyIceberg, with no Spark involved: create a namespace and table, append, read back three ways, then walk the snapshot history and time-travel to an earlier one. Requires the Lakekeeper stack enabled.
- **`Verify_Spark_And_S3.py`** — a diagnostic rather than a tutorial, in six numbered checks: cluster version, executors actually starting, Arrow round-tripping through gRPC, which buckets the deployment has, an R2 write-and-read-back, and whether Hetzner object storage is still reachable. Run this first when something is broken.
- **`NYC_Taxi_Pipeline.py`** — end-to-end bootstrap-to-S3 + Spark-analytics pattern using DuckDB for the upload step and Spark for the read+aggregate.

The minimal pattern is:

```python
from _nexus_spark import get_spark
spark = get_spark()
df = spark.createDataFrame([("a", 1), ("b", 2)], ["k", "v"])
df  # auto-rendered as paginated mo.ui.table.lazy
```

The `_nexus_spark` helper (also seeded into the workspace, at `nexus_seeds/marimo/_nexus_spark.py`) caches a single SparkSession across cells and notebooks within the same Python process — see its docstring for details.

### Spark SQL in SQL cells

Marimo has no `%sql` and `%python` magics. It has SQL cells and Python cells, and every SQL cell has an **engine**. One Python cell adds Spark to the engine menu:

```python
from _nexus_spark_sql import get_spark_sql
spark_sql = get_spark_sql()
```

After that, click **SQL** at the end of the notebook, choose `spark_sql` in the cell's footer and write Spark SQL. The default engine, DuckDB, runs inside the Marimo container and stays available. In the notebook file, such a cell is a call to `mo.sql`:

```python
by_department = mo.sql(
    f"""
    SELECT department, avg(salary) AS average FROM {employees_view} GROUP BY department
    """,
    engine=spark_sql,
)
```

- **The result is a Spark DataFrame.** Marimo shows its first rows, and the next cell can go on with `by_department.filter(...)` on the cluster. Only `.toPandas()` and `.collect()` load all rows into the 1 GiB container.
- **It is a query, not a copy.** Spark runs it again each time the result is used or displayed, so a result fails once a later cell drops its table.
- **Every statement works**, not only `SELECT`: `SHOW TABLES`, `DESCRIBE`, `EXPLAIN`, `CREATE TABLE`, `INSERT`. One statement per cell.
- **Keep a view's name in a variable.** With `employees_view = "employees"`, `df.createOrReplaceTempView(employees_view)` in a Python cell and `{employees_view}` in the query, Marimo knows that the query depends on that cell. With the name written directly into the SQL text it does not, and the SQL cell keeps its old result after the data changed.

**Why not `ibis.pyspark.connect(spark)`?** Marimo accepts it as an engine too, and earlier versions of this page recommended it. Measured with marimo 0.23.4 and ibis 10.5.0, it runs `SELECT` only: `SHOW TABLES`, `DESCRIBE` and `CREATE` fail with `object has no attribute 'subquery'`. It also loads every result completely into the container and sets the Spark session's time zone to UTC. The `_nexus_spark_sql` helper is a small Ibis backend of our own that hands the text to Spark unchanged.

The helper is part of the seeds, so an existing workspace needs `git pull` first, as described in the upgrade note above.

### S3 / Hetzner Object Storage

Hadoop S3A config (`fs.s3a.endpoint`, access key, secret key) is set on the **spark-connect server** side via env vars in `stacks/spark/docker-compose.yml`. The Marimo container also gets `HETZNER_S3_BUCKET` so notebooks can build `s3a://${HETZNER_S3_BUCKET}/...` paths. Setting Hadoop conf on the Marimo client side via `SparkSession.builder.config(...)` is a no-op for Connect — the remote driver doesn't see client-side conf.

### Gotcha: cancelling long Spark jobs

Marimo's red **Stop** button does NOT interrupt blocking gRPC calls. A long Spark query started from Marimo will keep running on the cluster even after Stop is pressed (upstream issue [marimo-team/marimo#3494](https://github.com/marimo-team/marimo/issues/3494)).

To kill a runaway query:

1. Open the Spark Master UI at `https://spark.<your-domain>`
2. Find the running app (`Running Applications` table)
3. Click the `(kill)` link next to it

The gRPC stream then fails back to Marimo, which surfaces a clean `MarimoInterrupt` and the cell can be re-run.

### Reactivity vs. Spark state

Marimo's reactive DAG re-runs cells when their upstream changes. The `spark` session is module-level cached in `_nexus_spark.py`, so multiple cells importing it share one Connect channel — Marimo never re-creates the session.

But: Marimo does NOT track mutations to attributes. `spark.conf.set("spark.sql.shuffle.partitions", "4")` from one cell will NOT cause downstream cells to re-execute. **Treat the SparkSession as immutable after build.** If you need a different config, call `_nexus_spark.stop_spark()` and then `get_spark()` again — that's an explicit reset.

## Iceberg catalogues (PyIceberg)

The image ships `pyiceberg==0.12.0`, the Python client for the Iceberg REST protocol. It talks to a catalogue directly over HTTP — no JVM, no Spark, no jar — which is why it is the way to reach Iceberg tables from a notebook. **Spark cannot do this today**; Iceberg publishes no runtime jar for the Spark 4.2 this project runs, which is measured and explained in [docs/stacks/spark.md](./spark.md#iceberg-is-not-available-from-spark-yet) and tracked in [#828](https://github.com/stefanko-ch/Nexus-Stack/issues/828).

No extras are installed with it, and none are needed: `to_arrow()`, `to_duckdb()`, `to_pandas()` and `to_polars()` import their target lazily, and pyarrow, duckdb and polars are all already in the image.

Writes additionally need `s3fs`, which is installed alongside it. Lakekeeper signs each S3 request on the client's behalf — Cloudflare R2 has no AWS STS endpoint — and PyIceberg implements that signing only in its fsspec FileIO. Without `s3fs` a write fails *after* the table has already been created in the catalogue, leaving a real but empty table behind.

With the [Lakekeeper](./lakekeeper.md) stack enabled, the seeded helper needs no arguments — `$LAKEKEEPER_URI` and `$LAKEKEEPER_WAREHOUSE` are set by the Marimo stack:

```python
from _nexus_iceberg import get_catalog

cat = get_catalog()
cat.list_namespaces()
```

The long form, for a catalogue the helper does not know about. Note the **in-cluster** URL — the public hostname sits behind Cloudflare Access and answers a client with an HTML login page:

```python
from pyiceberg.catalog import load_catalog

cat = load_catalog(
    "lakekeeper",
    **{"type": "rest", "uri": "http://lakekeeper:8181/catalog", "warehouse": "nexus"},
)

tbl = cat.load_table("my_namespace.my_table")
tbl.scan().to_polars()        # also .to_arrow(), .to_pandas()
```

Note where the conversions live: `scan()` returns a `DataScan`, and that is what carries them. `Table` itself only offers `to_polars()` as a shortcut — `Table.to_arrow()` and `Table.to_duckdb()` do not exist.

`to_duckdb` is the odd one out and does not fit the line above. It takes a **required** table name and returns a connection with the data registered under that name, rather than returning a frame:

```python
con = tbl.scan().to_duckdb("orders")
con.sql("SELECT country, count(*) FROM orders GROUP BY country").pl()
```

The `nexus` warehouse is created for you during spin-up by `render_lakekeeper_hook`, so there is nothing to set up by hand. `Getting_Started_Lakekeeper.py` is the guided walkthrough — snapshots, time travel, and what survives a teardown.

## Infisical secrets

Secrets stored in Infisical are auto-synced into the Marimo container's env on every spin-up. Reference them in notebook cells exactly as named in Infisical:

```python
import os
access_key = os.environ["R2_ACCESS_KEY"]
```

The sync writes to a dedicated `.infisical.env` file (not `.env`) so secret keys can't accidentally collide with Compose's `${VAR}` interpolation. Multi-line values (e.g. PEM keys) are skipped with a warning — they need a different transport mechanism (mount-as-file). The mechanism lives in `src/nexus_deploy/secret_sync.py`, run by the orchestrator's `secret-sync marimo` phase.

## Memory limits

| Container | Limit | Why |
|---|---|---|
| `marimo` | 1 GiB | gRPC client only, no driver-JVM. Plenty unless you pull huge `.toPandas()` results. |
| `spark-connect` | 1.5 GiB | Driver-JVM for ALL Connect clients. Bump if multiple notebooks run heavy queries concurrently. |
| `spark-worker` | 4 GiB | Executor — same as Jupyter setup. |

If a query OOMs, increase `stacks/spark/docker-compose.yml`'s `spark-connect` `deploy.resources.limits.memory`, NOT the Marimo container's.
