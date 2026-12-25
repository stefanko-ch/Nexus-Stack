---
title: "Apache Druid"
---

## Apache Druid

![Apache Druid](https://img.shields.io/badge/Apache_Druid-29F1FB?logo=apachedruid&logoColor=black)

**Fast aggregations over events, while new events keep arriving**

Druid is a columnar database that splits a table into time chunks. It reads Kafka and [Redpanda](redpanda.md) topics itself, and loads files with an SQL statement. The web console loads data, runs queries, and shows the parts of the cluster at work.

[Apache Pinot](pinot.md) has the same purpose, so the two can be compared on one topic. For broad SQL over data at rest, [ClickHouse](clickhouse.md) is the simpler choice.

| Setting | Value |
|---------|-------|
| URL | `https://druid.<domain>` (web console) |
| In-cluster | `http://druid:8888` (SQL at `/druid/v2/sql`, admin API) |
| Login | `admin` (a name Druid fixes) |
| Credentials | Password generated per deployment (Infisical folder `druid`) |
| Persistence | Docker volumes `druid-shared`, `druid-postgres-data`, `druid-zookeeper-data` and `druid-zookeeper-datalog` |
| Licence | Apache-2.0 |
| Website | [druid.apache.org](https://druid.apache.org) |

### Containers

| Container | Purpose |
|-----------|---------|
| `druid` | Router: the web console, and one address for everything else |
| `druid-coordinator` | Decides where data lives; starts and tracks loading tasks |
| `druid-broker` | Plans a query and merges the partial results |
| `druid-historical` | Answers queries over stored data |
| `druid-indexer` | Reads streams and files, and answers queries over what just arrived |
| `druid-zookeeper` | How the processes find each other |
| `druid-postgres` | Which data, tasks and users exist |

### Exercise 1: load a file with SQL

Log in at `https://druid.<domain>` as `admin` with `DRUID_PASSWORD` from Infisical. In **Query**, paste this and click **Run**. It loads one day of Wikipedia edits from the Druid website:

```sql
REPLACE INTO wikipedia OVERWRITE ALL
SELECT TIME_PARSE("timestamp") AS __time, page, "user", channel, added
FROM TABLE(
  EXTERN(
    '{"type":"http","uris":["https://druid.apache.org/data/wikipedia.json.gz"]}',
    '{"type":"json"}'
  )
) EXTEND ("timestamp" VARCHAR, page VARCHAR, "user" VARCHAR, channel VARCHAR, added BIGINT)
PARTITIONED BY DAY
```

Then query it:

```sql
SELECT channel, SUM(added) AS added, COUNT(*) AS edits
FROM wikipedia
GROUP BY 1
ORDER BY 2 DESC
LIMIT 5
```

`__time` is the column every Druid table has. `PARTITIONED BY` says how large its time chunks are.

### Exercise 2: query a stream while it arrives

Enable `redpanda`, `redpanda-datagen` and `druid`. The generator writes one shop event per second to the topic `test-events`.

**1. Start reading the topic.** Druid calls this a supervisor. From a notebook:

```python
import requests

DRUID = "http://druid:8888"
auth = ("admin", "<DRUID_PASSWORD>")

supervisor = {
    "type": "kafka",
    "spec": {
        "dataSchema": {
            "dataSource": "events",
            "timestampSpec": {"column": "timestamp", "format": "iso"},
            "dimensionsSpec": {
                "dimensions": [
                    "id",
                    {"type": "long", "name": "user_id"},
                    "event_type",
                    "browser",
                    "country",
                    {"type": "long", "name": "amount"},
                ]
            },
            "granularitySpec": {
                "segmentGranularity": "hour",
                "queryGranularity": "none",
                "rollup": False,
            },
        },
        "ioConfig": {
            "topic": "test-events",
            "consumerProperties": {"bootstrap.servers": "redpanda:9092"},
            "useEarliestOffset": True,
            "inputFormat": {
                "type": "json",
                "flattenSpec": {
                    "fields": [
                        {"type": "path", "name": "browser", "expr": "$.metadata.browser"},
                        {"type": "path", "name": "country", "expr": "$.metadata.country"},
                    ]
                },
            },
        },
        "tuningConfig": {"type": "kafka"},
    },
}
answer = requests.post(f"{DRUID}/druid/indexer/v1/supervisor", json=supervisor, auth=auth)
print(answer.status_code, answer.json())
```

For the `kafka` stack, use `kafka:9092`.

**2. Query it** in the console, and run it again a few seconds later. The table appears a few seconds after the supervisor started:

```sql
SELECT country, COUNT(*) AS purchases, SUM(amount) AS revenue
FROM events
WHERE event_type = 'purchase'
GROUP BY 1
ORDER BY 3 DESC
```

How far behind the stream the table is, in seconds:

```sql
SELECT TIMESTAMPDIFF(SECOND, MAX(__time), CURRENT_TIMESTAMP) AS lag_s FROM events
```

**3. Stop it** when you are done: **Supervisors**, the menu of `events`, **Terminate**. Otherwise it keeps one of the four task slots.

### If a stream shows no data

| What you see | Cause |
|--------------|-------|
| `Object 'events' not found`, supervisor `RUNNING` | No event has been stored yet. If it stays that way, look at the counters of the supervisor: a rising `unparseable` means that the timestamp does not match `timestampSpec` |
| A task waits and does not start | All four slots are taken. A load with SQL takes two at least |

### Security

Druid ships without a login. This stack turns on basic auth for every process, with one user for people and one, `druid_system`, that the processes use among themselves. More users and roles are created through the [security API](https://druid.apache.org/docs/latest/operations/security-user-auth).

### Resources

The limits add up to about 7 GB. With one stream and one loaded file, the seven containers used about 3.3 GB together. Leave other large stacks off while Druid runs on a 16 GB server.

### Persistence

Data is in `druid-shared`. Which data belongs to which table is in `druid-postgres-data`. Both are needed to read a table.

**They do not survive a teardown.** Druid is not in the R2 backup list. Keep the SQL statements and the supervisor in your workspace repository and run them again.
