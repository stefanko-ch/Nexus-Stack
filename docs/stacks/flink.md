---
title: "Apache Flink"
---

## Apache Flink

![Flink](https://img.shields.io/badge/Apache_Flink-E6526F?logo=apacheflink&logoColor=white)

**Distributed stream and batch processing engine with standalone cluster (JobManager + TaskManager)**

Apache Flink provides a framework for stateful computations over data streams and bounded datasets. This stack runs a standalone cluster with one JobManager and one TaskManager, accessible via the JobManager Web UI.

| Setting | Value |
|---------|-------|
| Default Port | `8081` (JobManager Web UI + REST API) |
| RPC Port | `6123` (internal only) |
| SQL Gateway | `http://flink-sql-gateway:8083` (internal only) |
| Suggested Subdomain | `flink` |
| Public Access | No (cluster management) |
| Website | [flink.apache.org](https://flink.apache.org) |
| Source | [GitHub](https://github.com/apache/flink) |

### Architecture

| Container | Image | Purpose |
|-----------|-------|---------|
| `flink-jobmanager` | `nexus-flink:1.20.1` | Cluster manager + Web UI (port 8081) |
| `flink-taskmanager` | `nexus-flink:1.20.1` | Task executor (connects to JobManager on 6123) |
| `flink-sql-gateway` | `nexus-flink:1.20.1` | REST API for Flink SQL (port 8083, `app-network` only) |

> **Custom image:** Based on the Docker Library `flink` image (multi-arch: amd64 + arm64) with the Kafka SQL and Apache Fluss connectors baked in. Note: `apache/flink` is amd64-only and does not work on ARM servers.

```text
                    ┌─────────────────────┐
                    │   Flink REST API     │
                    │   / Web UI :8081     │
                    └────────┬────────────┘
                             │
              ┌──────────────┴──────────────┐
              │                             │
     ┌────────┴────────┐          ┌─────────┴────────┐
     │  JobManager     │          │  TaskManager     │
     │  UI: port 8081  │          │  (no external UI)│
     │  RPC: 6123      │◄─────────│  slots: 2        │
     └─────────────────┘          └──────────────────┘
```

### Configuration

- **Task slots:** Configurable via `FLINK_TASKMANAGER_SLOTS` in `.env` (default: 2)
- **Configuration:** Passed via `FLINK_PROPERTIES` environment variable as multi-line key-value pairs

Key `FLINK_PROPERTIES` values:

| Property | Default | Description |
|----------|---------|-------------|
| `taskmanager.numberOfTaskSlots` | `2` | Parallel task slots per TaskManager |
| `taskmanager.memory.process.size` | `3072m` | Total TaskManager process memory |
| `jobmanager.memory.process.size` | `1024m` | Total JobManager process memory |

### Resource Limits

Docker resource limits prevent Flink from consuming all server resources:

| Container | CPU Limit | Memory Limit | CPU Reserved | Memory Reserved |
|-----------|-----------|-------------|-------------|-----------------|
| `flink-jobmanager` | 1 | 1 GB | 0.25 | 256 MB |
| `flink-taskmanager` | 2 | 4 GB | 0.5 | 512 MB |
| `flink-sql-gateway` | 1 | 1 GB | 0.1 | 256 MB |
| **Total** | **4** | **6 GB** | **0.85** | **1 GB** |

On a cx43 (8 vCPU, 16 GB RAM) this leaves 4 CPU and 10 GB RAM for other services. The SQL Gateway used about 130 MB after its start and about 280 MB after a handful of queries.

### Usage

1. Enable the Flink service in the Control Plane
2. Access the JobManager Web UI at `https://flink.YOUR_DOMAIN` to monitor the cluster
3. The Web UI shows registered TaskManagers, running jobs, and completed jobs
4. Submit jobs via the REST API at `https://flink.YOUR_DOMAIN/jars/upload`

### Submitting Jobs via REST API

```bash
# Upload a JAR
curl -X POST https://flink.YOUR_DOMAIN/jars/upload \
  -H "Content-Type: multipart/form-data" \
  -F "jarfile=@my-job.jar"

# Run the uploaded JAR (use jar ID from upload response)
curl -X POST https://flink.YOUR_DOMAIN/jars/<jar-id>/run \
  -H "Content-Type: application/json" \
  -d '{"entryClass": "com.example.MyJob"}'
```

### Kafka SQL Connector

The custom Flink image includes the `flink-sql-connector-kafka` JAR (`3.4.0-1.20`) pre-installed in `/opt/flink/lib/`. This enables Flink SQL to read from and write to Redpanda (Kafka-compatible) without manual JAR management.

**Example: Read from Redpanda via Flink SQL (Dinky)**

```sql
CREATE TABLE test_events (
    id STRING,
    `timestamp` STRING,
    user_id INT,
    event_type STRING,
    amount INT
) WITH (
    'connector' = 'kafka',
    'topic' = 'test-events',
    'properties.bootstrap.servers' = 'redpanda:9092',
    'properties.group.id' = 'flink-test',
    'scan.startup.mode' = 'earliest-offset',
    'format' = 'json'
);

SELECT * FROM test_events LIMIT 10;
```

> The `test-events` topic is automatically created by the Redpanda Datagen service with sample e-commerce events.

### Fluss Connector

The image also includes the Apache Fluss connector (`fluss-flink-1.20`, `1.0.0`), so Flink SQL can use the [Fluss](fluss.md) stack as a catalog of log and primary-key tables:

```sql
CREATE CATALOG fluss WITH (
  'type' = 'fluss',
  'bootstrap.servers' = 'fluss:9123',
  'client.security.protocol' = 'SASL',
  'client.security.sasl.mechanism' = 'PLAIN',
  'client.security.sasl.username' = 'nexus_fluss',
  'client.security.sasl.password' = '<FLUSS_PASSWORD>'
);
```

The password is in Infisical (folder `fluss`). The connector version matches the Fluss server version; change both together.

### SQL Gateway

The SQL Gateway takes Flink SQL over a REST API and runs it on this cluster, so a notebook, a script or another stack can use Flink SQL without the SQL client. Containers on `app-network`, such as Marimo, Jupyter and code-server, reach it at `http://flink-sql-gateway:8083`.

It has no login, and therefore no public address. This Python script needs nothing beyond the standard library:

```python
import json
import time
import urllib.request

GATEWAY = "http://flink-sql-gateway:8083"


def call(method, path, body=None):
    request = urllib.request.Request(
        GATEWAY + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def run(session, sql):
    """Run one statement and return its rows."""
    operation = call("POST", f"/v1/sessions/{session}/statements", {"statement": sql})["operationHandle"]
    path = f"/v1/sessions/{session}/operations/{operation}/result/0"
    rows = []
    while path:
        page = call("GET", path)
        rows += [row["fields"] for row in page.get("results", {}).get("data", [])]
        path = page.get("nextResultUri")
        if page["resultType"] == "NOT_READY":
            time.sleep(0.5)
    return rows


session = call("POST", "/v1/sessions", {"properties": {"execution.runtime-mode": "batch"}})["sessionHandle"]
try:
    print(run(session, "SELECT name, COUNT(*) FROM (VALUES ('a'), ('b'), ('a')) AS t(name) GROUP BY name"))
finally:
    call("DELETE", f"/v1/sessions/{session}")
```

It prints `[['a', 2], ['b', 1]]`. The Kafka and Fluss connectors work here too, because the gateway runs the same image as the cluster.

- **Errors:** a statement Flink rejects answers with HTTP 500, and the reason is in the response body. In Python, catch `urllib.error.HTTPError` and print `error.read().decode()`.
- **Tables belong to the session.** A table created in one session is unknown in the next one, unless it lives in a catalog such as Fluss. Without requests, a session ends after ten minutes.
- **Closing a session** cancels a `SELECT` that is still running. An `INSERT INTO` keeps running: `SHOW JOBS` lists it, and `STOP JOB '<id>'` ends it.
- **Each running job takes a task slot**, and there are two by default. When both are taken, the next statement waits until a job ends or is stopped.

The [REST endpoint reference](https://nightlies.apache.org/flink/flink-docs-release-1.20/docs/dev/table/sql-gateway/rest/) lists every call.

### Connecting from Other Services

Other services on `app-network` can submit jobs to the JobManager REST API:

```text
http://flink:8081
```
