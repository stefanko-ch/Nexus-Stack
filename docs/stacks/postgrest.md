---
title: "PostgREST"
---

![PostgREST](https://img.shields.io/badge/PostgREST-2C3E50?logo=postgresql&logoColor=white)

# PostgREST — Auto-generated REST API for any Postgres schema

> **Tables in `public` are readable.** Whoever gets past Cloudflare Access, and every container on `app-network`, can read the tables in the `public` schema of the shared `postgres` stack through this API. They cannot change a table. [What a request without a token may do](#what-a-request-without-a-token-may-do) shows how to allow writes or keep a table private.

PostgREST turns any Postgres database into a fully-featured REST API by introspecting its schema. Tables, views, and stored functions become endpoints with built-in filtering, ordering, pagination, embedded resources, and content negotiation (JSON, CSV). Zero schema definitions on the PostgREST side — the API surface **is** the database surface.

The auto-generated OpenAPI spec at the root (`/`) makes it trivial to explore in any Swagger-style UI; paste the URL into Hoppscotch for an interactive playground.

| Setting | Value |
|---------|-------|
| Image | `postgrest/postgrest:v14.12` |
| Port | `3009` (host) → `3000` (container) |
| Suggested Subdomain | `postgrest` → `https://postgrest.YOUR_DOMAIN` |
| Public Access | No — behind Cloudflare Access (email OTP) |
| Backing Database | The shared `postgres` stack on `app-network` |
| Connection Role | `nexus-postgres`, switching to `web_anon` for requests without a token |
| Default Schema | `public` |
| Website | [postgrest.org](https://postgrest.org) |
| Source | [GitHub](https://github.com/PostgREST/postgrest) |

## How it works

The compose env (`PGRST_DB_URI`, `PGRST_DB_SCHEMAS`, `PGRST_DB_ANON_ROLE`, `PGRST_JWT_SECRET`) is populated by [`service_env._render_postgrest`](https://github.com/stefanko-ch/Nexus-Stack/blob/main/src/nexus_deploy/service_env.py) from the Tofu-generated `random_password.postgrest_jwt_secret` and the shared-Postgres password — both pushed to Infisical (`/postgrest/POSTGREST_JWT_SECRET` and the shared `POSTGRES_PASSWORD`).

```text
HTTPS client  →  Cloudflare Access  →  Cloudflare Tunnel  →  postgrest:3000  →  postgres:5432
                  (email OTP)                                    (Go binary)        (shared)
```

## Try it out (Marimo notebook)

A seeded Marimo notebook walks through the full PostgREST API surface — list / filter / order / paginate, POST / PATCH / DELETE, and fetching the OpenAPI spec — using only stdlib (`urllib.request` + `json`, no extra `pip install`). If both **Marimo** and **PostgREST** are enabled, open `https://marimo.<domain>` and look for `nexus_seeds/marimo/Getting_Started_PostgREST.py`.

The notebook hits PostgREST at the internal `http://postgrest:3000` — bypassing Cloudflare Access since both containers share `app-network`. Source: [`examples/workspace-seeds/marimo/Getting_Started_PostgREST.py`](https://github.com/stefanko-ch/Nexus-Stack/blob/main/examples/workspace-seeds/marimo/Getting_Started_PostgREST.py).

## Typical workflow

1. **Create your schema** in the shared `postgres` stack — via [CloudBeaver](./cloudbeaver.md), [pgAdmin](./pgadmin.md), [Adminer](./adminer.md), or `psql`. Use the `public` schema (default) or add a custom schema and update `PGRST_DB_SCHEMAS`.

2. **Reload PostgREST's schema cache.** PostgREST caches the introspected schema at startup; new tables won't appear until you signal a reload:

   ```sql
   NOTIFY pgrst, 'reload schema';
   ```

   Run it on the shared `postgres`, right after creating the table. Restarting the container works too.

3. **Hit the API.** Every table in the configured schema is now an endpoint:

   ```bash
   # List rows
   curl https://postgrest.YOUR_DOMAIN/my_table

   # Filter + order + paginate
   curl 'https://postgrest.YOUR_DOMAIN/my_table?col=eq.foo&order=created_at.desc&limit=10'

   # Insert a row (needs a GRANT first, see below)
   curl -X POST https://postgrest.YOUR_DOMAIN/my_table \
     -H 'Content-Type: application/json' \
     -d '{"col":"bar"}'

   # Get the OpenAPI spec
   curl https://postgrest.YOUR_DOMAIN/
   ```

4. **Auth (JWT).** For non-anonymous requests, mint a short-lived HS256 token signed with `POSTGREST_JWT_SECRET` (found in Infisical at `/postgrest/POSTGREST_JWT_SECRET`). The token's `role` claim names the Postgres role PostgREST switches to for that request:

   ```bash
   # Example token (mint with any HS256 library, e.g. jwt.io or python-jose)
   curl https://postgrest.YOUR_DOMAIN/restricted_table \
     -H "Authorization: Bearer ${JWT}"
   ```

## What a request without a token may do

Such a request runs as the Postgres role `web_anon`. The deploy creates it with read access to every table in `public`, including tables `nexus-postgres` creates later. Writing answers `401`:

```json
{"code":"42501","message":"permission denied for table my_table"}
```

**Allow writes to one table.** Run this on the shared `postgres`, for example in CloudBeaver. The second line is needed when the table has a `serial` column:

```sql
GRANT INSERT, UPDATE, DELETE ON public.my_table TO web_anon;
GRANT USAGE ON SEQUENCE public.my_table_id_seq TO web_anon;
```

**Keep a table private.** Put it into another schema and take the read right away. PostgREST only serves the schemas in `PGRST_DB_SCHEMAS`, which is `public`:

```sql
CREATE SCHEMA private;
ALTER TABLE public.my_table SET SCHEMA private;
REVOKE SELECT ON private.my_table FROM web_anon;
```

A view in `public` that reads such a table still shows its rows, because a view reads with the rights of its owner. Move the view too, or create it `WITH (security_invoker = true)`.

`REVOKE SELECT ON public.my_table FROM web_anon` also works, but only until the next teardown.

**Tables that stay unreadable.** A table with row-level security returns no rows until it has a policy for `web_anon`. A table that a role other than `nexus-postgres` creates needs its own `GRANT SELECT`.

**Functions are open to everyone.** Postgres lets every role call a new function, and PostgREST serves it at `/rpc/<name>`. It normally runs with the rights of `web_anon`, so it can only read too. One declared `SECURITY DEFINER` runs with the rights of its owner, usually `nexus-postgres`, and can change anything. Restrict such a function:

```sql
REVOKE EXECUTE ON FUNCTION public.my_function FROM PUBLIC;
```

**A teardown resets these rights.** The backup of the shared database holds the tables and their rows, not who may access them. After the next spin-up `web_anon` can read everything in `public` again and write nothing, so run your `GRANT`s and `REVOKE`s again. A spin-up on a running server leaves them alone.

If you add a schema to `PGRST_DB_SCHEMAS`, grant `web_anon` access to it yourself.

**Coming from an older version:** these requests used to run as `nexus-postgres`, the superuser of the shared database. A client that writes without a token needs the `GRANT`s above, or a token.

## Caveats

- **Schema cache.** New tables / columns require a reload (`NOTIFY pgrst, 'reload schema'`) or a container restart. PostgREST does not poll the schema.

- **PostgREST inherits Postgres' RBAC fully** — a misconfigured GRANT means an anonymous DELETE works. Check with `\dp public.your_table` in psql.

- **A token can name any role**, `nexus-postgres` included, because PostgREST connects as the superuser. Treat `POSTGREST_JWT_SECRET` like that password.

## Documentation

- [PostgREST Tutorials](https://postgrest.org/en/stable/tutorials/) — step-by-step from zero to JWT-authenticated API
- [API Reference](https://postgrest.org/en/stable/references/api.html) — filtering, embedding, RPC syntax
