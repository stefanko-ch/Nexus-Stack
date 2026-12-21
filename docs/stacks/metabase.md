---
title: "Metabase"
---

## Metabase

![Metabase](https://img.shields.io/badge/Metabase-509EE3?logo=metabase&logoColor=white)

**Open-source business intelligence and analytics tool**

Metabase is an easy-to-use, open-source business intelligence tool that lets you ask questions about your data. Features include:
- Ask questions in plain English or SQL
- Create beautiful dashboards with drag & drop
- Connect to 20+ data sources (PostgreSQL, MySQL, MongoDB, etc.)
- Share insights with your team
- Schedule automated reports via email/Slack
- Embed charts in other applications

| Setting | Value |
|---------|-------|
| Default Port | `3000` |
| Suggested Subdomain | `metabase` |
| Public Access | No (contains business data) |
| Website | [metabase.com](https://www.metabase.com) |
| Source | [GitHub](https://github.com/metabase/metabase) |

> ✅ **Auto-configured:** Admin account is automatically created during deployment. Credentials are available in Infisical.

### Data persistence

Metabase's internal H2/DB and all user-created artefacts (dashboards, questions, collections, pulses, alerts, user settings) live under `/metabase-data` inside the container (`MB_DB_FILE` points there), bind-mounted onto `/mnt/nexus-data/metabase/` on the host.

`/mnt/nexus-data/` itself is **ephemeral host storage** — it's NOT a persistent Hetzner Volume anymore (RFC 0001 cutover replaced the block volume with **R2 snapshot/restore**). For Metabase artefacts to actually survive a teardown + spin-up cycle, the path is registered in `src/nexus_deploy/s3_restore.py::standard_targets` as an rsync target alongside Forgejo and Dify:

1. **Teardown** rsyncs `/mnt/nexus-data/metabase/` → `snapshots/<timestamp>/metabase/data/` on R2 before `tofu destroy` runs.
2. **Spin-up** rsyncs the latest snapshot back into `/mnt/nexus-data/metabase/` BEFORE the metabase container starts.
3. **Container start** — Metabase opens the H2 DB pre-populated with all the previous session's dashboards.

**What survives:** normal `teardown` + `spin-up` cycles, `tofu destroy` + `tofu apply`, scheduled teardown/spin-up workflows. All use the same R2 snapshot/restore cycle.

**What does NOT survive:** `gh workflow run destroy-all.yml -f confirm=DESTROY` if the operator also explicitly wipes the R2 bucket. By default the workflow preserves R2 (so snapshots stay), but an explicit R2-deletion drops Metabase state along with everything else.

The admin account is created on the first start and restored with the database after that. The teardown therefore keeps its password, so `METABASE_PASSWORD` in Infisical, folder `metabase`, keeps matching it. `destroy-all.yml` does not keep it: a database restored after that still has the old password, which Infisical no longer knows.

**Releases up to v0.93.1 did not keep any of this.** Metabase wrote its database to `/metabase.db` inside the container, outside the mounted directory, so nothing reached R2 and every teardown lost it. What was lost that way cannot be recovered. To carry over what a **running** Metabase of such a release holds, copy its database into the mounted directory before the teardown:

```bash
# 1. Note METABASE_PASSWORD from Infisical: the old release's teardown
#    replaces it there, but the copied database keeps it.
# 2. Stop Metabase, so that nothing writes to the database, and copy it.
#    /metabase.db is a directory here; the start script takes it over as it
#    is, file ownership included.
ssh nexus "docker stop metabase && docker cp metabase:/metabase.db /mnt/nexus-data/metabase/"
# 3. Tear down, move the stack to the newer release, spin up.
```
