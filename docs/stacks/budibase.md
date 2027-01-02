---
title: "Budibase"
---

## Budibase

![Budibase](https://img.shields.io/badge/Budibase-9981F5?logo=budibase&logoColor=white)

**Open-source low-code platform for building internal tools, CRUD apps, and dashboards**

Budibase is a low-code development platform for creating internal business applications. Features include:
- Drag-and-drop UI builder for forms, tables, charts, and custom components
- Native data source connectors (PostgreSQL, MySQL, MongoDB, REST/GraphQL APIs)
- Server-side automation with scheduled jobs and webhook triggers
- Built-in user management with role-based access control
- Custom React/JSX components and plugin system
- All-in-one container (CouchDB, Redis, MinIO bundled)

| Setting | Value |
|---------|-------|
| Default Port | `8096` |
| Suggested Subdomain | `budibase` |
| Public Access | No |
| Website | [budibase.com](https://budibase.com) |
| Source | [GitHub](https://github.com/Budibase/budibase) |

### Usage

1. Enable the service in the Control Plane
2. Open `https://budibase.YOUR_DOMAIN`
3. Sign in:
   - Email: your admin email, in Infisical as `BUDIBASE_USERNAME`
   - Password: from Infisical (`BUDIBASE_PASSWORD`, folder `budibase`)

Budibase creates this account while it starts. An account that already has the same
email keeps its password, so on a stack where you created one by hand, keep using the
password you chose.

### Persistent Data

All data (apps, databases, files) is stored in the `budibase_data` Docker volume and persists across container restarts.

**It does not survive a teardown.** Budibase is not in the R2 backup list. Export the apps to keep them. See [What survives a teardown](../concepts/lifecycle.md#what-survives-a-teardown).
