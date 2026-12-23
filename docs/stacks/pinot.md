---
title: "Apache Pinot"
---

## Apache Pinot

![Apache Pinot](https://img.shields.io/badge/Apache_Pinot-C0234E?logo=apache&logoColor=white)

**Real-time analytics on event streams**

Pinot is a columnar OLAP database whose tables read a Kafka or [Redpanda](redpanda.md) topic directly. An event can be queried with SQL about a second after it was produced, and no separate job loads it. That is the difference to [ClickHouse](clickhouse.md) and [StarRocks](starrocks.md), which are the better choice for broad SQL over data that is already at rest.

| Setting | Value |
|---------|-------|
| URL | `https://pinot.<domain>` (query console, schemas, tables) |
| In-cluster, controller | `http://pinot:9000` (admin REST API, `/sql`) |
| In-cluster, broker | `http://pinot:8099` (`/query/sql`, for client libraries) |
| Login | `nexus-pinot` |
| Credentials | Password generated per deployment (Infisical folder `pinot`) |
| Persistence | Docker volumes `pinot-data`, `pinot-zookeeper-data` and `pinot-zookeeper-datalog` |
| Licence | Apache-2.0 |
| Website | [pinot.apache.org](https://pinot.apache.org) |

### Exercise: query a stream while it arrives

Enable `redpanda`, `redpanda-datagen` and `pinot`. The generator writes one shop event per second to the topic `test-events`.

**1. Log in.** Open `https://pinot.<domain>` and log in as `nexus-pinot` with `PINOT_PASSWORD` from Infisical.

**2. Add the schema.** It says which columns the table has. In **Swagger REST API**, open `POST /schemas`, or send it from a notebook:

```python
import requests

PINOT = "http://pinot:9000"
auth = ("nexus-pinot", "<PINOT_PASSWORD>")

schema = {
    "schemaName": "events",
    "dimensionFieldSpecs": [
        {"name": "id", "dataType": "STRING"},
        {"name": "user_id", "dataType": "INT"},
        {"name": "event_type", "dataType": "STRING"},
        {"name": "browser", "dataType": "STRING"},
        {"name": "country", "dataType": "STRING"},
    ],
    "metricFieldSpecs": [{"name": "amount", "dataType": "INT"}],
    "dateTimeFieldSpecs": [
        {
            "name": "event_time",
            "dataType": "TIMESTAMP",
            "format": "TIMESTAMP",
            "granularity": "1:MILLISECONDS",
        }
    ],
}
print(requests.post(f"{PINOT}/schemas", json=schema, auth=auth).json())
```

**3. Add the table.** It names the topic, and how the nested JSON becomes columns:

```python
table = {
    "tableName": "events",
    "tableType": "REALTIME",
    "tenants": {},
    "metadata": {},
    "segmentsConfig": {
        "timeColumnName": "event_time",
        "replication": "1",
        "retentionTimeUnit": "DAYS",
        "retentionTimeValue": "7",
    },
    "tableIndexConfig": {
        "loadMode": "MMAP",
        "invertedIndexColumns": ["event_type", "country"],
    },
    "ingestionConfig": {
        "transformConfigs": [
            {"columnName": "event_time", "transformFunction": '"timestamp"'},
            {"columnName": "browser", "transformFunction": "JSONPATHSTRING(metadata, '$.browser')"},
            {"columnName": "country", "transformFunction": "JSONPATHSTRING(metadata, '$.country')"},
        ],
        "streamIngestionConfig": {
            "streamConfigMaps": [
                {
                    "streamType": "kafka",
                    "stream.kafka.topic.name": "test-events",
                    "stream.kafka.broker.list": "redpanda:9092",
                    "stream.kafka.consumer.type": "lowlevel",
                    "stream.kafka.consumer.factory.class.name": "org.apache.pinot.plugin.stream.kafka30.KafkaConsumerFactory",
                    "stream.kafka.decoder.class.name": "org.apache.pinot.plugin.inputformat.json.JSONMessageDecoder",
                    "stream.kafka.consumer.prop.auto.offset.reset": "smallest",
                    "realtime.segment.flush.threshold.rows": "100000",
                    "realtime.segment.flush.threshold.time": "1h",
                }
            ]
        },
    },
}
print(requests.post(f"{PINOT}/tables", json=table, auth=auth).json())
```

For the `kafka` stack, use `kafka:9092` as the broker list.

**4. Query it** in the query console, and run it again a few seconds later:

```sql
SELECT country, COUNT(*) AS purchases, SUM(amount) AS revenue
FROM events
WHERE event_type = 'purchase'
GROUP BY country
ORDER BY revenue DESC
```

How far behind the stream the table is, in milliseconds:

```sql
SELECT NOW() - MAX(event_time) AS lag_ms FROM events
```

`amount` is `0`, not `NULL`, for events without one, because Pinot stores a default value for missing metrics. Filter on `event_type` before averaging.

### If the table is refused

| Message | Cause |
|---------|-------|
| `Topic does not exist: test-events` | Pinot asks the broker for the topic when the table is created. Start the producer first, or create the topic: `docker exec redpanda rpk topic create test-events` |
| `TableDoesNotExistError` in a query | The table was not created. Look at the answer to `POST /tables` |
| A query fails and mentions the multi-stage query engine | Joins and subqueries need it. Put `SET useMultistageEngine=true;` in front of the query |

### Security

Pinot ships without authentication. This stack turns on basic auth on the controller, the broker and the server's admin API.

Pinot has no login on the ports its parts use to talk to each other: the query ports of the server and the minion's API. They are not published and not reachable from outside, but a container on `app-network` can connect to them. Do not keep data in Pinot that the other stacks must not see.

### Resources

Controller, broker, server and minion run in one JVM with a 1 GB heap. The limits are 2 GB for `pinot` and 512 MB for ZooKeeper. With one table and one event per second, the two used about 1 GB together.

### Persistence

Segments are in `pinot-data`, schemas and table definitions in the ZooKeeper volumes. Both are needed to read a table.

**They do not survive a teardown.** Pinot is not in the R2 backup list. Keep the schema and the table definition in your workspace repository and create them again. The table then reads the topic from the start, and only what the topic still holds comes back.
