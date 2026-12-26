---
title: "Apache Spark"
---

## Apache Spark

![Spark](https://img.shields.io/badge/Apache_Spark-E25A1C?logo=apachespark&logoColor=white)

> **Tier: proven** — promised to work on every release, across a teardown and restore, and fixed first. See [what each tier promises](../concepts/stacks.md#what-each-tier-promises).

**Distributed data processing engine with standalone cluster (Master + Worker + Spark Connect)**

Apache Spark provides a unified analytics engine for large-scale data processing. This stack runs a standalone cluster with one master, one worker, and a Spark Connect server, pre-configured with Hetzner Object Storage (S3) access.

| Setting | Value |
|---------|-------|
| Default Port | `8088` (Master Web UI) |
| Classic cluster port | `7077` (internal — Jupyter connects here) |
| Spark Connect port | `15002` (internal Docker network only — Marimo / future code-server connect here via `sc://spark-connect:15002`. NOT published to the host or routed via Cloudflare Tunnel.) |
| Suggested Subdomain | `spark` |
| Public Access | No (cluster management) |
| Website | [spark.apache.org](https://spark.apache.org) |
| Source | [GitHub](https://github.com/apache/spark) |

### Architecture

| Container | Image | Purpose |
|-----------|-------|---------|
| `spark-master` | `nexus-spark:4.2.0-python3.13` | Cluster manager + Web UI (port 8088); accepts classic-protocol clients on 7077 |
| `spark-worker` | `nexus-spark:4.2.0-python3.13` | Task executor (connects to master on 7077) |
| `spark-connect` | `nexus-spark:4.2.0-python3.13` | gRPC server on 15002 — driver-JVM for thin clients (Marimo, code-server). Connects to master like any other Spark application. |

> **Custom image:** The official `apache/spark:4.2.0` ships Python 3.10 (Ubuntu 22.04), but our Jupyter / spark-worker setup uses Python 3.13. PySpark requires matching Python versions between driver and executors. The custom Dockerfile installs one pinned, checksum-verified Python 3.13 build (python-build-standalone; the exact version is the `PYTHON_VERSION` argument in the Dockerfile) with pinned `pandas` and `pyarrow` from `requirements.txt`, so `@udf` and `pandas_udf` run on the workers, adds `hadoop-aws` + AWS SDK v2 JARs for S3A filesystem support, and pre-downloads the Spark Connect server JARs (`spark-connect_2.13-4.2.0.jar`, `spark-connect-common_2.13-4.2.0.jar`) into `/opt/spark/jars/` so the Connect server starts without ivy resolution at runtime.

### The S3A jars track Spark's bundled Hadoop

This is the part of a version bump that is easy to miss, because nothing fails at build time:

| Spark | bundles Hadoop | so `hadoop-aws` must be | and the AWS SDK v2 |
|---|---|---|---|
| 4.1.1 | 3.4.2 | 3.4.2 | 2.29.52 |
| 4.2.0 | **3.5.0** | **3.5.0** | **2.35.4** |

The Hadoop version comes from `spark-parent_2.13-<version>.pom`, and can be read straight out of the image (`ls /opt/spark/jars/ | grep hadoop-client-api`). The SDK version comes from `hadoop-project-<version>.pom`'s `aws-java-sdk-v2.version`. Leaving `hadoop-aws` behind produces a `NoSuchMethodError` deep inside a task rather than a build failure.

`hadoop-aws` 3.5.0 also introduced a compile-scope dependency that 3.4.2 did not have, `software.amazon.s3.analyticsaccelerator:analyticsaccelerator-s3` (1.3.1, from the same POM). It is **mandatory**, measured by removing the jar from the built image and repeating an `s3a://` write:

```text
java.lang.NoClassDefFoundError:
  software/amazon/s3/analyticsaccelerator/request/ObjectClient
```

`S3AFileSystem` loads it eagerly, not only under `fs.s3a.input.stream.type=analytics`. A `hadoop-aws` bump that updates only the two obvious names breaks every S3 path in the stack — which is why [Jupyter's](jupyter.md) `setup-s3a-jars.sh` downloads it too.

Every jar the Dockerfile downloads is verified against Maven Central's published SHA-1.

### S3 is configured in a file, not in the environment

`stacks/spark/conf/spark-defaults.conf` is rendered per deployment by `service_env._render_spark`. `spark-defaults.conf.template` beside the `conf/` directory is the reviewable copy; the rendered one is gitignored because it holds object-storage credentials.

**The compose file mounts the directory, not the file, and that distinction is load-bearing.** A single-file bind mount pins the inode. The deploy's rsync replaces files rather than rewriting them in place, so a container that outlives a redeploy keeps reading the copy it saw when it was created — indefinitely, while the deploy reports success. Measured on a live deployment:

```text
host      inode 260308  written 20:00:41  (carries the fix)
container inode 260310  written 15:48:40  (does not)
```

Mounting over `/opt/spark/conf` hides nothing: that directory does not exist in `apache/spark:4.2.0`. `SPARK_CONF_DIR` defaults to `$SPARK_HOME/conf` (`bin/load-spark-env.sh:33`), so this is where every `spark-submit`, `spark-shell` and `spark-sql` looks.

This is not a rule to copy blindly. [Unity Catalog](unity-catalog.md) cannot do either: mounting its `etc/conf` directory would hide the image's log4j2 configuration and its token-signing keys, and mounting a single file inside it would hit exactly the stale-inode bug above. That stack bakes its static configuration into the image and writes the rest at container start instead. The question to ask is what else lives in the target directory.

For stacks that do mount single files, the deploy now looks for this: it compares each mounted file with what the container reads and recreates the container when they differ. See [Debugging](../admin-guides/debugging.md#a-changed-configuration-file).

Before Spark 4.2.0 this stack set `SPARK_HADOOP_fs_s3a_*` environment variables instead. **They never did anything:**

```bash
docker run --rm --entrypoint sh apache/spark:4.2.0 -c 'grep -c SPARK_HADOOP /opt/entrypoint.sh'
# 0
```

That translation is a Bitnami-image feature. The official image does not do it, and Spark reads only `AWS_ENDPOINT_URL`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` from the environment. S3 access worked from [Jupyter](jupyter.md) only because `stacks/jupyter/spark-init.py` reads the same variables with `os.environ.get()` and applies them by hand — which is why Jupyter still sets them and a test allows it there.

A config file is also the only place that reaches every process that matters. Spark Connect does **not** propagate driver-side `SparkConf`, so a client that sets a property gets ignored; `--conf` flags in the compose `command:` would configure `spark-connect` alone, leaving the master, the workers and any interactive `spark-shell` untouched.

Credentials are scoped per bucket (`fs.s3a.bucket.<name>.endpoint`), because this deployment can reach two stores with different endpoints. A global `fs.s3a.endpoint` would have to be wrong for one of them.

**`endpoint.region` is required, not decorative.** Writing to R2 without one fails on the first deploy with:

```text
AWSBadRequestException ... Status Code: 400, Request ID: null
```

A bare 400 with a null request id — R2 rejects the request before parsing it, so there is no error code to look up. Hetzner Object Storage tolerates the omission, which is exactly why both are set: one store working says nothing about the other. `auto` is the value Cloudflare documents for R2; for Hetzner the region is the first label of the endpoint host (`fsn1.your-objectstorage.com` → `fsn1`).

The file also widens `spark.redaction.regex`. Spark's default is `(?i)secret|password|token`, which hides `fs.s3a.secret.key` and leaves `fs.s3a.access.key` visible — and the master UI on port 8088 renders the environment page for every running application.

```text
   ┌──────────────────────┐          ┌──────────────────────┐
   │  Jupyter PySpark     │          │  Marimo PySpark      │
   │  (driver-JVM local)  │          │  (gRPC client only)  │
   └──────────┬───────────┘          └──────────┬───────────┘
              │ spark://spark-master:7077       │ sc://spark-connect:15002
              │ (classic standalone)            │ (gRPC + Arrow)
              ▼                                 ▼
     ┌────────────────┐                 ┌──────────────────┐
     │  Spark Master  │                 │  Spark Connect   │
     │   UI: 8088     │ ◄───── 7077 ────│   driver-JVM     │
     │   port 7077    │                 │   port 15002     │
     └───────┬────────┘                 └─────────┬────────┘
             │                                    │
             ▼                                    │
     ┌────────────────┐                           │
     │  Spark Worker  │ ◄─── tasks (both ─────────┘
     │  (executors)   │       protocols converge here)
     └───────┬────────┘
             │ S3 (hadoop-aws)
             ▼
     ┌────────────────────────┐
     │ Cloudflare R2  and/or   │
     │ Hetzner Object Storage  │
     │ (per-bucket s3a config) │
     └────────────────────────┘
```

Both protocols hit the same worker pool — applications submitted via classic 7077 and via Connect 15002 share the worker's cores and memory according to standard Spark FIFO scheduling.

### Configuration

- **Worker cores:** Configurable via `SPARK_WORKER_CORES` (default: 2)
- **Worker memory:** Configurable via `SPARK_WORKER_MEMORY` (default: 3g)
- **S3 access:** Configured in the rendered `conf/spark-defaults.conf`, per bucket, for whichever of Cloudflare R2 and Hetzner Object Storage have credentials. See the section above — the `SPARK_HADOOP_fs_s3a_*` environment variables this used to name never applied.

### Resource Limits

Docker resource limits prevent Spark from consuming all server resources:

| Container | CPU Limit | Memory Limit | CPU Reserved | Memory Reserved |
|-----------|-----------|-------------|-------------|-----------------|
| `spark-master` | 1 | 1 GB | 0.25 | 256 MB |
| `spark-worker` | 2 | 4 GB | 0.5 | 512 MB |
| `spark-connect` | 1 | 1.5 GB | 0.25 | 256 MB |
| **Total** | **4** | **6.5 GB** | **1.0** | **1024 MB** |

On a cax31 (8 vCPU, 16 GB RAM) this leaves 4 CPU and ~9.5 GB RAM for other services. The `spark-connect` container holds the driver-JVM for ALL Connect clients (Marimo, future code-server) — bump its memory if multiple notebooks run heavy queries concurrently.

### Usage

1. Enable the Spark service in the Control Plane
2. Access the Master Web UI at `https://spark.YOUR_DOMAIN` to monitor the cluster
3. The Web UI shows registered workers, running applications, and completed jobs
4. Use Jupyter PySpark to submit jobs to the cluster (auto-configured)

### Connecting from Jupyter (classic protocol)

When both Spark and Jupyter are enabled, Jupyter automatically connects to the cluster on port 7077:

```python
from pyspark.sql import SparkSession
spark = SparkSession.builder \
    .master("spark://spark-master:7077") \
    .getOrCreate()

# Run a query
spark.sql("SELECT 1 as test").show()
```

> No configuration needed — `SPARK_MASTER` is automatically set to `spark://spark-master:7077` when the Spark stack is enabled. Jupyter's driver-JVM lives in the Jupyter container; the worker runs the executors.

### Connecting from Marimo (Spark Connect)

When both Spark and Marimo are enabled, Marimo talks to the `spark-connect` server at port 15002 via gRPC. The driver-JVM lives in the `spark-connect` container, NOT in Marimo — Marimo is a thin client (no JDK, no full pyspark).

```python
from pyspark.sql.connect.session import SparkSession
spark = SparkSession.builder.remote("sc://spark-connect:15002").getOrCreate()
spark.sql("SELECT 1 as test").show()
```

A pre-built helper module ships in the workspace seed at `marimo/_nexus_spark.py` — see [docs/stacks/marimo.md](./marimo.md) for the recommended pattern.

### Connect vs. Classic — when to use which

- **Classic (`spark://...:7077`)**: Jupyter today. Driver runs in the client. Full PySpark API surface, including the bits that haven't been ported to Connect yet (some RDD operations, certain UDF modes). Heavier client (needs JDK + full pyspark).
- **Connect (`sc://...:15002`)**: Marimo today, code-server in the future. Driver runs server-side in the `spark-connect` container. Thin client (gRPC + Arrow). Better fit for reactive notebooks; first-class formatter support in Marimo. Some advanced features have caveats — check the [Spark Connect compatibility matrix](https://spark.apache.org/docs/latest/spark-connect-overview.html#what-is-supported-in-spark-40) before relying on niche APIs.

Both protocols submit applications to the same `spark-master`, so they share the worker's resources.

### Iceberg is not available from Spark yet

Nexus-Stack ships two Iceberg REST catalogues — [Lakekeeper](./lakekeeper.md) and, later, Polaris — but **Spark cannot talk to either of them today**. Reaching an Iceberg catalogue from Spark needs the `iceberg-spark-runtime` jar built for the exact Spark version, and no such jar exists for the Spark 4.2.0 this stack runs.

Measured on 2026-09-09, against Maven Central:

| Artefact | Status |
|---|---|
| `iceberg-spark-runtime-4.2_2.13` | does not exist — HTTP 404 |
| `iceberg-spark-runtime-4.1_2.13` | exists, newest version `1.11.0` (2026-05-19) |

The 4.1 jar is not a workaround. Loading it on Spark 4.2.0 fails on the first statement:

```text
java.lang.IncompatibleClassChangeError: class org.apache.iceberg.spark.source.SparkView
  can not implement org.apache.spark.sql.connector.catalog.View,
  because it is not an interface
```

Spark 4.2 turned `View` from an interface into a class; the jar was compiled against the interface form. That is a binary incompatibility, not a configuration mistake, and it surfaces while `SparkCatalog` is being loaded — so it happens for every catalogue type, REST included. The older `4.0_2.13` build is further from 4.2, not closer.

Support for Spark 4.2 was merged into Iceberg's `main` branch on 2026-09-04 ([apache/iceberg#14984](https://github.com/apache/iceberg/pull/14984)) but is in no release. When Iceberg next releases, re-run the check below; if it succeeds, the Spark side can be wired up (tracked in [#828](https://github.com/stefanko-ch/Nexus-Stack/issues/828)):

```bash
# 1. Has a 4.2 build appeared? 404 means still not.
curl -s -o /dev/null -w '%{http_code}\n' \
  https://repo1.maven.org/maven2/org/apache/iceberg/iceberg-spark-runtime-4.2_2.13/

# 2. If it has, substitute the new coordinate here and confirm it runs.
docker run --rm apache/spark:4.2.0 /opt/spark/bin/spark-sql --master 'local[1]' \
  --packages org.apache.iceberg:iceberg-spark-runtime-4.2_2.13:<VERSION> \
  --conf spark.sql.extensions=org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions \
  --conf spark.sql.catalog.local=org.apache.iceberg.spark.SparkCatalog \
  --conf spark.sql.catalog.local.type=hadoop \
  --conf spark.sql.catalog.local.warehouse=/tmp/warehouse \
  -e "CREATE TABLE local.p.t (id INT) USING iceberg; INSERT INTO local.p.t VALUES (1); SELECT * FROM local.p.t;"
```

**Until then, use PyIceberg from Marimo.** It speaks the Iceberg REST protocol directly over HTTP — no JVM, no jar, no version matrix — and is installed in the Marimo image. See [docs/stacks/marimo.md](./marimo.md). Delta Lake is unaffected by any of this and keeps working from Spark through [Unity Catalog](./unity-catalog.md).
