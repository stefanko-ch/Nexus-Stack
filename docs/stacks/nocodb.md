---
title: "NocoDB"
---

## NocoDB

![NocoDB](https://img.shields.io/badge/NocoDB-1F2937?logo=nocodb&logoColor=white)

**Open-source Airtable alternative that turns any database into a smart spreadsheet**

NocoDB turns any database into a smart spreadsheet with a modern web UI. Create tables, views, forms, and automations without code. All data is stored in a dedicated PostgreSQL database.

| Setting | Value |
|---------|-------|
| Default Port | `8091` (mapped from internal `8080`) |
| Suggested Subdomain | `nocodb` |
| Public Access | No (Cloudflare Access) |
| Website | [nocodb.com](https://nocodb.com) |
| Source | [GitHub](https://github.com/nocodb/nocodb) |

### Architecture

The stack includes:
- **NocoDB** - Web application (Airtable-like spreadsheet interface)
- **PostgreSQL** - Dedicated database for NocoDB metadata and user data

### Usage

1. Access at `https://nocodb.<domain>`
2. Default credentials:
   - Username: `admin_email` (from Infisical: `NOCODB_USERNAME`)
   - Password: From Infisical (`NOCODB_PASSWORD`)
3. Auto-setup creates the admin account on first deployment
4. Create bases, tables, views, forms, and automations

### Data Persistence

NocoDB stores all data in the PostgreSQL database and application data volume. Both live in Docker volumes on the server (`nocodb-data`, `nocodb-db-data`).

**They do not survive a teardown.** NocoDB is not in the R2 backup list. Export tables as CSV or Excel to keep them. See [What survives a teardown](../concepts/lifecycle.md#what-survives-a-teardown).
