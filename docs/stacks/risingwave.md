---
title: "RisingWave"
---

## RisingWave

![RisingWave](https://img.shields.io/badge/RisingWave-0065FF?logoColor=white)

**PostgreSQL-compatible streaming database for real-time analytics**

RisingWave is a cloud-native streaming database that uses SQL to process streaming data. It provides a PostgreSQL-compatible interface for creating materialized views that are incrementally maintained as new data arrives. Built-in connectors for Kafka/Redpanda sources and sinks.

| Setting | Value |
|---------|-------|
| Default Port | `5691` (Dashboard UI) |
| PostgreSQL Port | `4566` (wire protocol) |
| Suggested Subdomain | `risingwave` |
| Public Access | No |
| Website | [risingwave.com](https://risingwave.com) |
| Source | [GitHub](https://github.com/risingwavelabs/risingwave) |

### Configuration

- **Default user:** `root` (no password in single-node mode)
- **Default database:** `dev`
- **Dashboard:** Web UI for monitoring streaming jobs at port 5691
- **PostgreSQL port:** 4566 for external clients (psql, Adminer, CloudBeaver, DBeaver, JDBC)
- **Metrics port:** 1250 (Prometheus, scraped by Grafana stack automatically)
- **Storage file size:** 32 MB instead of the default 256 MB (`stacks/risingwave/risingwave.toml`). With the default, RisingWave does not start in a container of this size.
- **Security:** In single-node mode, the PostgreSQL endpoint on port 4566 has no authentication. Do not expose this port to the public Internet; if you open firewall access, strictly allowlist trusted source IPs and keep the port closed otherwise.

### Usage

1. Enable the service in Control Plane
2. Access `https://risingwave.YOUR_DOMAIN` for the Dashboard UI
3. Connect via psql: `psql -h YOUR_SERVER -p 4566 -U root -d dev`
4. Connect via Adminer: Select PostgreSQL, server `risingwave:4566`, user `root`, database `dev`

### Monitoring

RisingWave exports Prometheus metrics on port 1250, which are automatically scraped by the Grafana Prometheus instance. The Dashboard UI at port 5691 uses these metrics to display cluster health, throughput, and streaming job performance.

### Example: live figures from a Redpanda topic

A web shop writes every click and purchase to a Redpanda topic. RisingWave reads
the topic, keeps the figures up to date, and writes them back to a second topic.

Enable **RisingWave**, **Redpanda**, **Redpanda Datagen** and **Redpanda Console** in
the Control Plane. The data generator writes one event per second to the topic
`test-events`; [its page](./redpanda-datagen.md) shows what an event looks like. Run
the statements below with any of the clients above.

**1. Read the topic.** A source stores nothing. It describes where the events are
and which fields they have:

```sql
CREATE SOURCE shop_events (
  id VARCHAR,
  "timestamp" TIMESTAMPTZ,
  user_id INT,
  event_type VARCHAR,
  amount INT,
  metadata STRUCT<browser VARCHAR, country VARCHAR>
) WITH (
  connector = 'kafka',
  topic = 'test-events',
  properties.bootstrap.server = 'redpanda:9092',
  scan.startup.mode = 'earliest'
) FORMAT PLAIN ENCODE JSON;
```

**2. Keep the figures up to date.** A materialized view is a query whose result
RisingWave stores and corrects with every new event. Views can build on each other:

```sql
CREATE MATERIALIZED VIEW purchases AS
SELECT id, "timestamp", user_id, amount, (metadata).country AS country
FROM shop_events
WHERE event_type = 'purchase';

CREATE MATERIALIZED VIEW revenue_by_country AS
SELECT country, count(*) AS orders, sum(amount) AS revenue
FROM purchases
GROUP BY country;
```

**3. Look at the last five minutes only.** Events that get older than that leave the
result by themselves:

```sql
CREATE MATERIALIZED VIEW events_last_5_minutes AS
SELECT event_type, count(*) AS events
FROM shop_events
WHERE "timestamp" > now() - INTERVAL '5 minutes'
GROUP BY event_type;
```

**4. Query the result.** Run this twice, a few seconds apart. The numbers go up:

```sql
SELECT * FROM revenue_by_country ORDER BY revenue DESC;
SELECT * FROM events_last_5_minutes ORDER BY events DESC;
```

**5. Write the figures to another topic.** From here on, every change to a country's
figures becomes a message in `revenue-by-country`, with the country as its key.
Another application reads the latest message per key:

```sql
CREATE SINK revenue_to_redpanda FROM revenue_by_country WITH (
  connector = 'kafka',
  topic = 'revenue-by-country',
  properties.bootstrap.server = 'redpanda:9092',
  primary_key = 'country'
) FORMAT UPSERT ENCODE JSON;
```

**6. See it run.** The topic's messages are in Redpanda Console, and the
RisingWave dashboard shows the source, the views and the sink as connected streaming
jobs.

**Clean up** when you are done, and disable Redpanda Datagen. This removes the views
and the sink too:

```sql
DROP SOURCE shop_events CASCADE;
```

The topics stay in Redpanda.
