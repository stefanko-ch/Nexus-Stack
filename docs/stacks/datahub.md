---
title: "DataHub"
---

## DataHub

![DataHub](https://img.shields.io/badge/DataHub-1890FF?logoColor=white)

**What data exists, where it comes from, and who looks after it**

DataHub is a data catalog. Recipes read the metadata of databases, dbt projects, dashboards and orchestrators. People then search it, follow lineage from a report back to its source tables, and add owners, tags, glossary terms and descriptions.

[OpenMetadata](openmetadata.md), [Marmot](marmot.md) and [ODD Platform](odd-platform.md) are the other catalogs here. Marmot is the light one; DataHub and OpenMetadata are the two large ones.

| Setting | Value |
|---------|-------|
| URL | `https://datahub.<domain>` |
| In-cluster | `http://datahub-gms:8080` (REST and GraphQL API, needs an access token) |
| Login | `datahub` (a name DataHub fixes) |
| Credentials | Password generated per deployment (Infisical folder `datahub`) |
| Persistence | Docker volumes `datahub-postgres-data` and `datahub-opensearch-data` |
| Licence | Apache-2.0 |
| Website | [datahub.com](https://datahub.com) |

### Containers

| Container | Purpose |
|-----------|---------|
| `datahub` | The web interface |
| `datahub-gms` | The metadata service behind it, and the API |
| `datahub-actions` | Runs the recipes that are started in the interface |
| `datahub-upgrade` | One-shot: creates tables and search indexes, then exits |
| `datahub-opensearch` | Search index and lineage graph |
| `datahub-postgres` | The metadata, and DataHub's event queue |

DataHub usually runs with Kafka. This stack uses its [PostgreSQL queue](https://github.com/datahub-project/datahub/blob/v1.10.0/docs/pgqueue-design.md) instead, which is meant for small and medium deployments and saves a broker.

### Exercise: catalog a database

Enable `postgres` and `datahub`, and create a table and a view to look at, for example in [CloudBeaver](cloudbeaver.md):

```sql
CREATE TABLE customers (id INT PRIMARY KEY, name TEXT, country TEXT);
CREATE TABLE orders (id INT PRIMARY KEY, customer_id INT REFERENCES customers (id), amount NUMERIC);
COMMENT ON TABLE orders IS 'One row per order';
CREATE VIEW revenue_by_country AS
SELECT c.country, SUM(o.amount) AS revenue
FROM orders o JOIN customers c ON c.id = o.customer_id
GROUP BY c.country;
```

**1. Log in** at `https://datahub.<domain>` as `datahub` with `DATAHUB_PASSWORD` from Infisical.

**2. Give DataHub a login of its own.** Create a role with a password you choose:

```sql
CREATE ROLE nexus_datahub_reader LOGIN PASSWORD '<password>';
```

It needs no further rights. The recipe below reads table names, columns, keys, comments and view definitions, and PostgreSQL shows those to every role. The rows of your tables stay closed to it. Do not use `nexus-postgres` here: that is the administrator of the whole server.

Then, in DataHub under **Data Sources**, tab **Secrets**, create `POSTGRES_READER_PASSWORD` with that password. DataHub stores it encrypted, and the recipe refers to it by name.

**3. Create the source.** Under **Data Sources**, click **Create Source**, choose PostgreSQL, and enter this as the recipe (YAML):

```yaml
source:
  type: postgres
  config:
    host_port: "postgres:5432"
    database: postgres
    username: nexus_datahub_reader
    password: "${POSTGRES_READER_PASSWORD}"
    include_view_lineage: true
```

Save and run it. The first run downloads the PostgreSQL connector from PyPI, so it needs internet access and takes a little longer.

**4. Look at the result.** Search for `orders`: the description is the table comment. Open `revenue_by_country` and its **Lineage** tab: the view depends on `orders` and `customers`.

**5. Add what a database does not know:** an owner, a tag, and a description of a column.

Other stacks are reached the same way, by container name. The [list of sources](https://docs.datahub.com/integrations) has a recipe for each.

### API

Create an access token under **Settings**, **Access Tokens**, and send it as `Authorization: Bearer <token>` to `http://datahub-gms:8080`. Without a token the API answers `401`.

### Other people

The account `datahub` is the only one at the start. Invite others under **Settings**, **Users & Groups**. They need Cloudflare Access to the stack as well.

### Security

DataHub's documentation and images carry well-known default values: the login `datahub`/`datahub`, the secret between its services, and the key that encrypts saved credentials. All of them are generated per deployment here. Usage reports to the DataHub project are switched off.

OpenSearch and PostgreSQL are on an internal network that only the DataHub containers share.

### Resources

The limits add up to 6.5 GB, and `datahub-upgrade` takes up to 1.5 GB more while it runs at the start. After a first ingestion the containers used about 3.1 GB together. Leave other large stacks off while DataHub runs on a 16 GB server.

### Persistence

**The volumes do not survive a teardown.** DataHub is not in the R2 backup list. Recipes bring the technical metadata back, but owners, tags and descriptions that were added by hand are gone. Keep the recipes in your workspace repository.
