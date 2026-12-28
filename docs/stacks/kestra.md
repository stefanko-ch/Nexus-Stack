---
title: "Kestra"
---

## Kestra

![Kestra](https://img.shields.io/badge/Kestra-6047EC?logo=kestra&logoColor=white)

> **Tier: proven** — promised to work on every release, across a teardown and restore, and fixed first. See [what each tier promises](../concepts/stacks.md#what-each-tier-promises).

**Modern workflow orchestration for data pipelines & automation**

A powerful, event-driven workflow orchestration platform for building data pipelines, ETL processes, and infrastructure automation:
- Declarative YAML workflows
- Event-driven triggers (cron, webhooks, file, message queues)
- 400+ plugins (AWS, GCP, Azure, databases, APIs)
- Real-time execution monitoring
- Built-in code editor with live preview
- Docker-in-Docker task execution

| Setting | Value |
|---------|-------|
| Default Port | `8085` (→ internal 8080) |
| Suggested Subdomain | `kestra` |
| Public Access | **Never** (always protected) |
| Website | [kestra.io](https://kestra.io) |
| Source | [GitHub](https://github.com/kestra-io/kestra) |

> ⚠️ **Kestra 2.0, and there is no way back.** The stack runs `kestra/kestra:v2.0.8`,
> the release the `v2.0` tag pointed to when it was pinned (identical digest —
> checked). Kestra is a `proven` stack, so it takes no patch release unasked. Upstream is
> explicit that the upgrade is one-way: *"Several 2.0 migrations are
> irreversible: in particular, the BasicAuth password rehash prevents rollback
> to 1.x."* A database that has been through 2.0's Flyway migrations cannot be
> served by a 1.x image again.
>
> Kestra's Postgres is in the R2 persistence set (see
> [Persistence](#persistence)), so a spin-up restores the previous database
> and Kestra migrates it on start. Every stack has run 2.0
> since this pin, so the dumps in R2 are 2.0 databases; restoring a 1.x dump
> into 2.0 has not been tested.
>
> What was checked against 2.0 before the bump, all by registering the actual
> flows against a local 2.0 instance:
>
> | | |
> |---|---|
> | Flow registration (`POST /api/v1/flows`) | works — 200 |
> | `git` plugin tasks this stack uses | all present: `SyncFlows`, `SyncNamespaceFiles`, `PushFlows` |
> | Basic auth | still works; the generated password needs no special characters |
> | Browser UI without credentials | still open (`/ui/` → 200), so the no-popup promise above still holds |
> | Seeded + system flows | all six accepted by a fresh 2.0 |
>
> **`Loop` is not a drop-in for `ForEach`.** It runs each iteration as its
> own *sub-execution*, which changes the variables and the output shape.
> Measured on 2.0 by executing flows, not merely registering them:
>
> | expression | result |
> |---|---|
> | `{{ taskrun.value }}` | FAILED — "Unable to find `value`" |
> | `{{ item.value }}`, `{{ item.index }}` | SUCCESS |
> | `{{ outputs.x[item.value].y }}` | FAILED |
> | `{{ outputs.x.y }}` | SUCCESS — the iteration already scopes it |
>
> **Registering a flow does not validate it.** All six flows returned HTTP
> 200 on `POST /api/v1/flows` while still carrying `taskrun.value`, which
> only fails when an execution reaches the expression. Anything checked
> against Kestra has to be *run*.
>
> Three things had to change first, all in this repo rather than in Kestra:
> `io.kestra.plugin.core.flow.ForEach` is removed (now `Loop`), and
> `io.kestra.core.models.triggers.types.Schedule` is removed (now
> `io.kestra.plugin.core.trigger.Schedule`). 1.0.60 accepted the old trigger
> type and 2.0 rejects it with `422 Could not resolve type id`. And the
> `substring` Pebble filter in `parallel-http-fetch-to-r2.yaml` does not
> exist — **not in 2.0 and not in 1.0.60 either**, so that flow's upload
> step could never have run on any version this stack has shipped. `slice`
> is the filter that works on both.
>
> **They did, and it broke on the first real run.** Both system flows failed
> with `Failed to export flows from Kestra for namespace <ns>` and an HTML
> body reading `302 Found … cloudflare`. `git.PushFlows` and `git.SyncFlows`
> call Kestra's own REST API, and upstream resolves that URL as
> `kestra.tasks.sdk.authentication.url` → `kestra.url` → `http://localhost:8080`.
> This stack has to set `kestra.url` for the UI's absolute links, so the
> working fallback was never reached and the tasks were handed the
> Cloudflare-Access hostname.
>
> Fixed by setting `kestra.tasks.sdk.authentication` explicitly — internal URL
> plus the basic-auth credentials 2.0 now requires for such calls. The two URLs
> are deliberately different: `kestra.url` stays public for the browser.

> ⚠️ **Auth:** Cloudflare Access (email OTP) gates the UI at the edge, and Kestra 2.0 adds its own login behind it. `basic-auth: enabled: false` does not remove that: the UI page loads without credentials, but its API calls get 401 until the user logs in, and `GET /api/v1/configs/login` answers `isBasicAuthInitialized: true` (#942). Measured on the running server: `GET /ui/` without credentials returns 200, `GET /api/v1/main/flows/...` returns 401, and 200 with them. The login is `KESTRA_ADMIN_USER` / `KESTRA_ADMIN_PASSWORD` from Infisical. The password survives a rebuild teardown, which excludes it from the destroy, so a login the browser remembered keeps working. So `KESTRA_ADMIN_USER` / `KESTRA_ADMIN_PASSWORD` are **not** spare forward-compat values: they are what `kestra.tasks.sdk.authentication` (above) hands to `git.PushFlows` / `git.SyncFlows`, and removing them breaks those tasks while leaving the UI working — a failure that looks unrelated to auth.

**Which email is the login.** `KESTRA_ADMIN_USER` (Infisical: `kestra/KESTRA_USERNAME`) is the stack user's email — the first entry of `user_email` — and `ADMIN_EMAIL` only on a stack without one (`BootstrapEnv.kestra_username`, #960). It is also `ADMIN_EMAIL` when the user's address is one Kestra refuses: Kestra accepts only ASCII addresses, and on a refused one it keeps its old stored login, so the deploy's API calls would get 401. Before, it was always `ADMIN_EMAIL`, so every student of a class saw the instructor's address in Kestra. Kestra writes the configured credentials over its stored ones on every start, so an existing stack switches on its next spin-up without a database change.

### Architecture

The stack includes:
- **Kestra** - Main workflow engine with web UI
- **PostgreSQL** - Database for workflow state and metadata

### Health check

The `kestra` container asks Kestra's own `/health` every 30 seconds, on the
management port 8081 inside the container. That answer covers the database
connection too. After three failures in a row Docker shows the container as
`unhealthy`:

```bash
ssh nexus "docker inspect -f '{{json .State.Health}}' kestra"
```

`unhealthy` is a status only; Docker does not restart the container for it.
With its database gone for about a minute, Kestra 2.0.8 stops by itself, and
the restart policy starts it again.

### Persistence

A teardown saves Kestra to R2 and the next
spin-up restores it:

| What | Where it lives | How it is saved |
|---|---|---|
| Flows written in the UI, executions, logs, triggers | `kestra-postgres` | `pg_dump` before the stack stops |
| Namespace files from the UI's editor, execution outputs | `/mnt/nexus-data/kestra/storage` (bind mount on `/app/storage`) | rsync of the directory, Kestra stopped |

**Which copy wins depends on the namespace.** `system.flow-sync` runs on every
spin-up, after the restore, and loads two namespaces from the workspace repo
with `delete: true`:

- `nexus-tutorials.*`, from the seeded examples;
- `my-flows.*`, which a scheduled flow pushes from the UI to the repo every
  10 minutes.

In those two namespaces the repo is canonical: a flow created or changed in the
UI less than 10 minutes before a teardown is restored from the dump and then
replaced, or deleted, by the repo's older version. Flows in **any other
namespace** are not touched by the sync, so the database dump is what brings
them back.

The database is restored after `docker compose up`, so Kestra is already
running on an empty database by then. The restore stops the `kestra`
container before replacing the database and starts it again once `pg_restore`
has finished. It cannot write into a half-restored database, and it starts on
the restored flows and triggers instead of what it cached from the empty one.
If the restore fails, the spin-up stops with Kestra left stopped.

A server that still has the old `kestra_kestra-data` named volume has it
copied into the bind mount once, while the directory is empty, with the old
container stopped first so none of its writes miss the copy. The copy goes to
a sibling directory that replaces the empty one only once it is complete, so a
copy that fails halfway is retried on the next spin-up. The volume is left in
place.

### Secrets in the logs

Kestra replaces a secret in the execution log with `******`, but only where the
exact value appears. **If a filter changes the value, the log shows it in clear
text.** Measured on Kestra 2.0.8 with a secret holding `abc'def`:

| Expression in a `Log` task | Log |
|---|---|
| `{{ secret('X') }}` | `******` |
| `{{ secret('X') \| trim }}`, which changes nothing here | `******` |
| `{{ secret('X') \| replace({"'": "''"}) }}` | `abc''def` |

This is not limited to `Log` tasks. The DuckDB tasks (`Query` and `Queries`)
write the finished SQL to the log at level `DEBUG`, and a syntax error repeats
the SQL at level `ERROR`. So a changed secret inside the SQL is readable there
too, for anyone who can open the execution.

Store the secret in Infisical in the form the flow needs, so that no filter is
necessary.

### Authentication & RBAC

| Layer | What it does |
|---|---|
| **Cloudflare Access** (edge) | Email OTP. No unauthenticated request ever reaches the container. Audit log of who authenticated lives in the CF dashboard. |
| **Kestra Basic-Auth** | Set to `enabled: false`, but Kestra 2.0 enforces the login anyway — see the Auth note above and `stacks/kestra/docker-compose.yml`. Basic-Auth in OSS Kestra is a single shared account — **it does NOT give per-user attribution**. Real per-user attribution requires EE + SSO. |
| **Kestra namespaces** | Flow-level access boundaries (`my-flows.*`, `nexus-tutorials.*`). Independent of who's logged in — used for organizing flows, not gating them. |

## PostgreSQL 18

Kestra's database runs `postgres:18-alpine`, matching what upstream ships in its own compose file.

This needs no action across a teardown: the database travels through R2 as a `pg_dump`, which is independent of the PostgreSQL major version, and is restored into a fresh 18 cluster on every spin-up.

⚠️ **A data directory that carries over physically from an older major,
rather than through a dump, makes the container refuse to start —
deliberately.**

PostgreSQL 18's entrypoint scans for a cluster left in a pre-18 location and
exits rather than ignoring it:

```text
Error: in 18+, these Docker images are configured to store database data in a
       format which is compatible with "pg_ctlcluster" …
       Counter to that, there appears to be PostgreSQL data in:
         /var/lib/postgresql
```

That check runs only when `PGDATA` is left at its default, which is why this
stack mounts at `/var/lib/postgresql` and sets no `PGDATA` — the layout
docker-library/postgres recommends for 18+. Pointing `PGDATA` at a
subdirectory of the old mount would also keep the data in the volume, but it
silences the scan: the server would never look at the old cluster and would
start an empty one instead. Loud beats quiet.

The way out is a `pg_dump` from a container on the old major and a restore
into the new one; [postgres.md](./postgres.md#version) has the detail.
