---
title: "Troubleshooting"
description: "Common issues and solutions for Nexus-Stack"
order: 5
---

# Troubleshooting Guide

## First stop: open Portainer

Before SSH-ing into the box or hunting through GitHub Actions logs, open Portainer at `https://portainer.<your-domain>`. It's a [core service](../stacks/portainer.md) — always running, never an opt-in — exactly so you can reach it when something else is broken.

Portainer surfaces the things you're most likely to need:

| Symptom | Where to look in Portainer |
|---|---|
| Service web UI returns 502 / Bad Gateway | Containers → `<service-name>` → check **Status** column. `Restarting` or `Exited` → click into it → **Logs** tab |
| Container restarting repeatedly / exited with code 137 / `docker inspect` shows `OOMKilled: true` | Containers → `<service-name>` → **Stats** tab → memory graph against `deploy.resources.limits.memory` from the compose |
| Image pull failed during a fresh deploy | Images → search the failing image name → if missing, the worker never pulled it (likely auth / network) |
| Port collision after enabling a new service | Networks → `app-network` → cross-check the listed containers' published ports |
| A container won't start and the compose looks fine | Containers → `<name>` → **Inspect** → look at the actual env vars Docker injected vs the `.env` file you expected |

If Portainer itself is the broken thing (rare — it's a single Go binary, no DB), fall back to SSH and the rest of this guide.

> ℹ️ **Not every "running" container shows a green "healthy" badge.** Some stacks intentionally omit a `healthcheck:` block — typically because the upstream image is too minimal to support a shell-based probe (no `sh`/`curl`/`wget` available), or because reachability is verified externally via the Cloudflare Tunnel front-door instead. Docker reports those containers as just `running` (no health decoration). That's expected; only an actually-coloured **orange "unhealthy"** badge or a `Restarting`/`Exited` status indicates a real problem. If you need to know which specific stacks are in this category, check each `stacks/<name>/docker-compose.yml` for the presence or absence of `healthcheck:`.

## Firewall Management

### External TCP Access Not Working

**Symptoms:**
- Connection timeout when accessing services via external TCP ports (e.g., RedPanda 9092, PostgreSQL 5432, Garage 3900)
- Databricks notebooks fail with connection errors
- `docker ps` shows ports are not mapped to host (e.g., `5432/tcp` instead of `0.0.0.0:5432->5432/tcp`)

**Root Cause:**
The infrastructure was deployed before firewall rules were activated in the Control Plane, or firewall rules were changed after deployment.

**Solution:**
Re-run the Spin Up workflow to regenerate firewall override files and restart services:

```bash
gh workflow run spin-up.yml
```

This triggers `python -m nexus_deploy run-pipeline` which:
1. Fetches active firewall rules from OpenTofu state
2. Generates `docker-compose.firewall.yml` override files for each service (the firewall-configure phase)
3. Restarts services with port mappings (e.g., `9092:19092` for RedPanda, `5432:5432` for PostgreSQL) via the compose-up phase
4. Configures SASL authentication for RedPanda external listener

**Verification:**
After re-deployment, verify ports are mapped:

```bash
ssh nexus "docker ps --format 'table {{.Names}}\t{{.Ports}}' | grep -E '(redpanda|postgres|garage)'"
```

Expected output:
```
postgres           0.0.0.0:5432->5432/tcp, [::]:5432->5432/tcp
redpanda           0.0.0.0:9092->19092/tcp, [::]:9092->19092/tcp, ...
garage             0.0.0.0:3900->3900/tcp, [::]:3900->3900/tcp, ...
```

### PostgreSQL Healthcheck Failing

**Symptoms:**
- PostgreSQL container logs show repeated errors: `FATAL: database "nexus-postgres" does not exist`
- Container may be stuck in unhealthy state

**Root Cause:**
The healthcheck command `pg_isready -U nexus-postgres` defaults to connecting to a database with the same name as the user. Since the user is `nexus-postgres` but the database is named `postgres`, the healthcheck fails.

**Solution:**
This has been fixed. If you encounter this issue, pull the latest changes and re-deploy:

```bash
git pull origin main
gh workflow run spin-up.yml
```

The healthcheck now correctly specifies the database: `pg_isready -U nexus-postgres -d postgres`

### RedPanda SASL Authentication Not Configured

**Symptoms:**
- RedPanda logs don't show SASL user creation
- Kafka clients fail with authentication errors when connecting externally
- Internal connections (kafka-ui) work fine

**Root Cause:**
The firewall override file wasn't generated, so the `RP_BOOTSTRAP_USER` environment variable was never set.

**Solution:**
Re-run the Spin Up workflow to generate the firewall override with SASL configuration:

```bash
gh workflow run spin-up.yml
```

**Verification:**
Check that the firewall override exists and includes SASL config:

```bash
ssh nexus "cat /opt/docker-server/stacks/redpanda/docker-compose.firewall.yml"
```

Expected output should include:
```yaml
environment:
  RP_BOOTSTRAP_USER: "nexus-redpanda:XXXX"
```

## Hetzner Capacity / `resource_unavailable`

**Symptom:** the `Apply infrastructure` step in the workflow fails with a Hetzner API error like:

```
Error: server type cx43 is not available in hel1
```

or, more generically, a `resource_unavailable` rejection during `tofu apply`.

**Root cause:** Hetzner sells out of specific instance types in specific datacenters during capacity crunches. Both ARM (`cax*`) and x86 (`cx*` / `cpx*`) are affected; the situation can change hour-by-hour.

### Automatic fallback (default since #536)

The `Select Hetzner capacity` step that runs *before* `Apply infrastructure` queries Hetzner's Cloud API (`/v1/server_types`, where each type carries a `locations` array with an `available` flag per location) and picks the first available `<server_type>:<location>` pair from a preference list. The default list — `cx43`, `cx53`, `cpx42`, `cpx52`, `cpx62`, each across `hel1`/`fsn1`/`nbg1` (15 combinations, see [src/nexus_deploy/hetzner_capacity.py](../../src/nexus_deploy/hetzner_capacity.py)) — covers three EU regions across five shared-CPU tiers (cheapest first, Intel→AMD silicon failover), so a typical capacity crunch is handled without operator intervention. The order keeps the historical project-default region (`hel1`) first so a fresh install without `SERVER_PREFERENCES` lands in the same location (`hel1`) as before this feature was added. The actual datacenter within that location (`hel1-dc2`, etc.) is still chosen by Hetzner — `server_location` only pins the location, not a specific DC.

You can see what the step picked in the workflow log. The lines mirror the default preference list above (or whatever override is configured), one entry per pair, in priority order:

```
✓ select-capacity: chose cx43:fsn1
  ✗ 1. cx43:hel1
  → 2. cx43:fsn1
  ✓ 3. cx43:nbg1
  ✓ 4. cx53:hel1
  ✓ 5. cx53:fsn1
  ...
```

`✗` = sold out, `✓` = available, `→` = picked.

### When every preference is out of stock

If every entry in the preference list is sold out, the step fails the workflow with the per-pair status block AND a pointer to the Hetzner Cloud Console. To unblock:

1. Open the [Hetzner Cloud Console](https://console.hetzner.cloud/) → your project → **Add Server**. The create-server UI greys out out-of-stock `<type>:<location>` combinations live, so you immediately see what's available right now. (The Hetzner API the workflow queries is the same data source — but the Console adds it up visually.)
2. Override the preference list by setting `SERVER_PREFERENCES` in your GitHub repository's variables (Settings → Secrets and variables → Actions → Variables → `SERVER_PREFERENCES`) to a comma-separated list, e.g. `cpx62:fsn1, cpx62:nbg1, cx53:hel1`. The first available pair wins, so order entries by preference.
3. Re-run the workflow.

### Operator overrides

| Variable | Effect |
|---|---|
| `SERVER_PREFERENCES` (repo variable, comma list) | Highest priority. `cx43:fsn1, cpx52:nbg1, cpx62:hel1` etc. |
| `server_preferences = "..."` line in `config.tfvars` | Used if `SERVER_PREFERENCES` is unset. |
| `SERVER_TYPE` + `SERVER_LOCATION` (legacy single pair) | Used if neither of the above is set. Effectively a 1-element preference list — the workflow still hard-fails when that one pair is out of stock; widen to a list to get capacity-fallback. |
| Built-in default | Last resort — see list above. |

### Local-dev / dry-run

When `HCLOUD_TOKEN` is not set in the environment (e.g. running the CLI locally without a Hetzner account), the step soft-skips with a stderr warning and leaves `config.tfvars` untouched. The deploy then proceeds with whatever pair is already in the file.

### Why the fallback exists

Hetzner ARM (`cax*`) availability has been chronically constrained since early 2026 and is now ~40% MORE expensive than equivalent x86 (was ~50% cheaper at project start), so the default list excludes ARM entirely. If you need ARM, add it explicitly: `SERVER_PREFERENCES = "cax31:fsn1, cax31:nbg1, cx43:fsn1"`.

## Ubuntu 26.04 and uutils coreutils

Ubuntu 26.04 replaced GNU coreutils with the Rust reimplementation
[uutils](https://uutils.github.io/coreutils/) as its default userland.
Around 80 utilities changed implementation; `cp`, `mv` and `rm` stayed
GNU.

They are close, not identical. Two things to know when a deploy fails
on 26.04 in a way it never did on 24.04:

**Error messages differ in shape.** GNU names the offending path —
`install: cannot stat '/dev/stdin': No such file or directory`. uutils
is terser and may print only `install: No such file or directory`. If
you are looking at a message with no path in it, that alone is a hint
about which implementation produced it.

**Passing a device path where a file is expected can fail.** The
spin-up failure that surfaced this wrote the rclone config with
`install -m 600 /dev/stdin <<'EOF'`, asking `install` to resolve a
*path* to a heredoc. That aborted the restore before it produced any
output, so the workflow log showed one line and nothing else.

The fix, and the pattern to prefer whenever you write a file that
holds credentials:

```bash
mkdir -p "$HOME/.config/rclone"
TMP=$(mktemp "$HOME/.config/rclone/.rclone.conf.XXXXXX")
trap 'rm -f "$TMP"' EXIT
cat > "$TMP" <<'EOF'
...
EOF
mv -fT "$TMP" "$HOME/.config/rclone/rclone.conf"
```

Four things this gets right, and each of them is a way the shorter
forms go wrong:

- **`cat` reads file descriptor 0** and performs no path lookup, so it
  cannot fail the way `install /dev/stdin` did.
- **Mode 0600 from the first byte.** `mktemp` creates with that mode by
  construction and `mv` is a rename, so the mode survives. A plain
  redirect would create the file 0644.
- **No symlink-follow.** `mktemp` opens `O_EXCL` under a name that did
  not exist, and `mv` *replaces* a symlink at the destination rather
  than writing through it. A `rm -f` followed by a redirect leaves a
  window in which the destination can be re-pointed.
- **Atomic for readers.** The consumer sees the old file or the new
  one, never a half-written one left by a session that died mid-write.
- **`-T` on the `mv`.** Without it, a destination that happens to be a
  *directory* makes `mv` move the temp file inside it rather than
  replacing it — and the `trap` then cleans a path that no longer holds
  the file, leaving the credentials sitting in `rclone.conf/`. `-T`
  forces file semantics for every destination shape. It exists on GNU
  and uutils; BSD `mv` has no equivalent, which matters only if you
  reuse this pattern outside Linux.

The `trap` matters specifically because the temp file holds
credentials: without it, every failed run strands one under a fresh
name.

**Where else to look.** Any rendered remote script that shells out to
coreutils is a candidate. Bash-heavy paths in this project are the
deploy pipeline, the rendered `s3_persistence` snapshot and restore
scripts, and the per-service configure hooks. Failures there tend to be
quiet — wrong output rather than a non-zero exit — so a green step is
not proof.

## A hostname stops resolving after a teardown or destroy

**Symptom.** Right after a teardown, `destroy-all` or a re-deploy, a service
URL stops working from your machine — while the stack itself is healthy.
SSH fails before it even reaches Cloudflare:

```text
dial tcp: lookup ssh.example.com: no such host
Connection closed by UNKNOWN port 65535
```

A browser shows a DNS error rather than a Cloudflare Access login. Other
people, or the same laptop on a different network, reach the service fine.

**Cause.** A teardown deletes the DNS records; the spin-up recreates them.
In the window between, every lookup legitimately answers `NXDOMAIN`, and
your resolver caches that. The record comes back — your resolver keeps
serving the "does not exist" it learned.

### Confirm it in one step

Ask both resolvers the same question, and read the **status** rather than the
answer — an empty answer section and an `NXDOMAIN` look identical with
`+short`:

```bash
dig ssh.example.com +noall +comment | grep -o "status: [A-Z]*"            # yours
dig ssh.example.com @1.1.1.1 +noall +comment | grep -o "status: [A-Z]*"   # Cloudflare
```

`NXDOMAIN` from yours and `NOERROR` from Cloudflare is this problem. Both
`NXDOMAIN` means the record really is gone — check the spin-up finished.

To see which resolver your machine uses, read the whole output rather than
the first block. macOS keeps several resolver configurations, and a VPN or a
`search`-domain entry can put a scoped one ahead of the DHCP-supplied
default:

```bash
scutil --dns          # macOS — look for the block matching your domain
```

### Flushing the local cache: when it helps and when it cannot

```bash
sudo dscacheutil -flushcache && sudo killall -HUP mDNSResponder
```

This empties **macOS's own** cache. If that is where the stale answer sits,
it fixes the problem outright — worth trying first, it costs nothing.

It cannot do more than that. The next lookup goes to your router, hotspot or
ISP resolver, and if the stale negative answer is cached *there*, it comes
straight back. That cache is not reachable from your machine, which is what
makes the flush look like it did nothing.

### Why waiting can take longer than the TTL suggests

Read the zone's negative TTL from the `AUTHORITY` section of a query for a
name that does not exist, rather than from the SOA record directly:

```bash
dig no-such-name.example.com +noall +authority
# example.com.  1800  IN  SOA  ns.example.com. dns.example.com. 2414374634 10000 2400 604800 1800
#               ^^^^                                                                        ^^^^
```

Both numbers matter. RFC 2308 defines the effective negative-cache TTL as the
**minimum** of the SOA record's own TTL (first `^^^^`) and its `MINIMUM` field
(last). `dig example.com SOA +short` shows only the second, so a zone whose
SOA TTL is lower would be read wrong. For this project's zone both are 1800,
which is where the thirty minutes below come from.

Thirty minutes — but that is thirty minutes from the moment the resolver last
asked **upstream**, not from the teardown. Your own queries do not reset it:
while the entry is cached the resolver answers from cache and the TTL simply
counts down. When it expires, the next query goes upstream again — and if the
record is still gone, a fresh negative answer is cached with a fresh thirty
minutes.

So during a long outage the entry is renewed every half hour, and what
governs is the **last renewal before the record came back**. Worked example
from a real incident: `destroy-all` at 14:56, spin-up finished at 17:21, and
at 17:39 the resolver still answered `NXDOMAIN` — nearly three hours after
the teardown, and neither broken nor ignoring the TTL. Its last upstream
query simply fell shortly before 17:21.

The practical consequence: after a spin-up completes, allow up to the full
negative TTL before concluding something else is wrong.

### Fix

Point your machine at a public resolver. This does **not** make you immune — a
public resolver caches negative answers the same way, and querying it during
the outage window leaves it holding one too. What it does is take your router,
hotspot or ISP resolver out of the path, so the only cache in play is one you
can compare against directly. That is usually enough, because the stale entry
is nearly always the local one:

```bash
networksetup -getdnsservers Wi-Fi                      # note this first
networksetup -setdnsservers Wi-Fi 1.1.1.1 8.8.8.8      # macOS
```

`empty` is how you go back to whatever DHCP hands out:

```bash
networksetup -setdnsservers Wi-Fi empty
```

It restores the *automatic* configuration, not a manual one you had before —
which is why the first command above is worth running and keeping.

Use the right service name — `networksetup -listallnetworkservices` lists
them; a USB or Bluetooth tether is not `Wi-Fi`.

For a single hostname, right now, without changing your network settings.
Both lines together, in this order:

```bash
sudo sed -i '' '/# nexus-temp$/d' /etc/hosts
echo "104.21.11.47 ssh.example.com # nexus-temp" | sudo tee -a /etc/hosts
```

Any Cloudflare edge IP works, because the tunnel is selected by SNI rather
than by address — take whatever `dig +short <host> @1.1.1.1` returns.

Remove it once you no longer need it; the address is not guaranteed to stay
valid:

```bash
sudo sed -i '' '/# nexus-temp$/d' /etc/hosts
```

**Why the marker, and why the delete comes first.** `/etc/hosts` is read top
to bottom and the first match wins. Appending without removing leaves the
previous entry ahead of the new one, so after the edge IP changes you would
still be pinned to the old address — with a file that looks like it was
updated. Deleting by marker rather than by hostname also leaves alone any
mapping for the same host that was there for another reason and that you did
not put there.

## A workflow on a Forgejo runner refuses to store a secret

A lifecycle run on a Forgejo-hosted fork stops with:

```text
repo-secret.sh: refusing to send GH_TOKEN in cleartext to http://forgejo:3000/api/v1
repo-secret.sh: use https, or point GITHUB_API_URL at loopback if the forge runs on this host
```

The step is doing the right thing. `GITHUB_API_URL` inside a Forgejo job
is the address the runner registered with, and that token may write every
repository secret, so the script will not put it on a cleartext
connection that is not loopback. A first-time Setup Control Plane run
hits this while storing the R2 credentials it has just minted.

**Cause:** the runner is registered with the old plaintext address. Since
#888 the CI proxy serves TLS on `https://forgejo-tls:3443` and the
runner registers with that.

**Fix:** run a spin-up on a release that contains #888. Nothing has to be
done by hand — `ensure_data_dirs` writes the certificate before the
containers start, and the runner's entrypoint notices that its `.runner`
file still names the old address and rewrites it. The token stays the
same, so the registration on the forge remains valid.

**To confirm afterwards**, from a job or from the runner:

```bash
ssh nexus "docker exec forgejo-runner cat /data/.runner" | grep address
ssh nexus "docker logs forgejo-runner --tail 5"          # expect: declared successfully
```

If the runner instead restart-loops with a TLS error, check that the
certificate and bundle exist and that the proxy is serving:

```bash
ssh nexus "ls -l /mnt/nexus-data/forgejo-ci-tls/"        # proxy.crt, proxy.key, bundle.crt
ssh nexus "docker logs forgejo-git-proxy --tail 20"
```

`bundle.crt` is the system CA store with our certificate appended, so it
is a few hundred kilobytes rather than a few. A server with no system
store does not get a narrower bundle: the deploy stops at
`no system CA bundle at /etc/ssl/certs/ca-certificates.crt`, because
jobs would otherwise fail on every public HTTPS call. Deleting the three
files and re-running the spin-up regenerates them.

## A spin-up refuses to adopt the Forgejo service token

```text
❌ ERROR: 2 Access service tokens are named 'nexus-example-com-forgejo-token'.
   Refusing to guess which one the external management plane holds.
```

The Access service token for Forgejo is kept across a teardown and imported
back on the next spin-up (#892). That only works while the name identifies one
token. Two of them means an earlier preserve-and-adopt cycle did not complete —
typically a spin-up that minted a new one while the old was still in the
account.

**Fix:** decide which one the management plane actually uses — it is the one
whose client id matches the `CF-Access-Client-Id` in that system's secret
store — and delete the others under *Zero Trust → Access → Service Auth*. Then
re-run the spin-up.

Guessing is exactly what the step refuses to do: adopting the wrong token
would let OpenTofu build the policy around a credential the caller does not
hold, and the caller would get Access's login redirect instead of the API,
with nothing in any log saying why.

## An API behind Cloudflare Access answers 302

```text
Forgejo API redirected (302) on GET /repos/… — refusing to follow.
```

It looks like a wrong address, but it usually is a failed sign-in. When a request carries
no valid service token, Access answers with a redirect to its login page,
`https://<team>.cloudflareaccess.com/…`, not with a `401`. A client that follows the
redirect gets the HTML of that page and may report a parse error instead.

**Check:** look at the `Location` header of the response the caller got. If it names
`cloudflareaccess.com`, the request never reached the service. A request of your own only
shows something if it sends the same `CF-Access-Client-Id` and `CF-Access-Client-Secret`
headers: without them, Access always redirects.

**Fix:** compare the client id the caller sends with the tokens under *Zero Trust → Access
controls → Service credentials*, and check that the application has a *Service Auth*
policy naming that token. A teardown deletes the `ssh` and `infisical` tokens and the next
spin-up creates new ones; only the Forgejo token is kept.

**In newer Cloudflare accounts you see `401` or `403` instead**, with the same causes. That
is Cloudflare's
[strict service token authentication](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/#strict-service-token-authentication),
a setting for the whole account that Nexus-Stack does not touch. It is always on in Zero
Trust organizations created since 5 October 2026. In older ones you can turn it on under
*Zero Trust → Access controls → Access settings*. It applies only to requests that send
service token headers, and for those it ignores the email policies.

## The Cloudflare account is out of Access service tokens

```text
Error: error creating access service token: access.api.error.org_has_exceeded_allowed_token_count (12067)
❌ tofu apply failed (exit 1): the Cloudflare account has no room for another Access service token (error 12067); not retrying.
```

Cloudflare allows a fixed number of Access service tokens per account and counts
those of every stack in it, plus any you created yourself. Its
[account limits](https://developers.cloudflare.com/cloudflare-one/account-limits/)
page names the number: 1,000 in December 2026. A running stack uses two, and a third with
`ENABLE_FORGEJO_SERVICE_TOKEN`:

| Token | Used by | Deleted by |
|---|---|---|
| `nexus-<domain-with-dashes>-ssh-token` | the workflows, for SSH through the tunnel | the teardown |
| `nexus-<domain-with-dashes>-infisical-token` | the Control Plane, to read Infisical | the teardown |
| `nexus-<domain-with-dashes>-forgejo-token` | an external management plane | Destroy All, or a spin-up on a running stack with the variable switched off. A teardown keeps it |

Switching `ENABLE_FORGEJO_SERVICE_TOKEN` off while the stack is down leaves its
token in the account: the teardown took it out of the OpenTofu state, and the next
spin-up only looks for it while the variable is on. Delete that one by hand.

**Fix:** open *Zero Trust → Access controls → Service credentials* in the Cloudflare
dashboard and look for tokens of stacks that no longer exist, for example one whose
OpenTofu state was lost before it was destroyed. The *Last seen* column helps, but
it is not proof: a stack that is down has not used its token either. Delete those,
or tear down a running stack in the same account, then run the spin-up again. It
continues where it stopped, because OpenTofu records each resource as it creates it.

Deleting a token in use cuts off whatever signs in with it, and its secret cannot be
read again. For that reason nothing searches the account for unused tokens. The only
one ever deleted by its name is a stack's own Forgejo token, by its Destroy All.

## A stack is enabled in the Control Plane but the deploy stops naming it

The deploy now fails, with a message like:

```
Services enabled in D1 that the services.yaml of this ref does not have: only-on-a-branch
```

The Control Plane's enabled-service list lives in Cloudflare D1, which knows
nothing about branches, and every workflow the Control Plane dispatches runs
against `main`. So the two can disagree, and the deploy is the place it
surfaces.

Two causes, and the message names both:

- **The stack lives on a branch that is not merged yet.** Enabling it in the
  Control Plane works — D1 accepts any name — but `main` has no
  `services.yaml` entry for it. Deploy the branch instead:

  ```bash
  gh workflow run spin-up.yml --ref feat/my-branch
  ```

  This is the only way to spin up an unmerged stack; the Control Plane's
  buttons deliberately cannot choose a ref, so that nobody can deploy
  somebody else's feature branch from the web UI.

- **The stack was removed from `services.yaml` and its D1 row outlived it.**
  `sync-deployed-state.sh` inserts and updates rows, and never deletes them,
  so a row keeps its enabled state indefinitely after the service is gone.

The fix depends on which of the two it is, and the difference matters —
disabling is right for one and wrong for the other.

**Removed from `services.yaml`:** open **Stacks** in the Control Plane and
disable it. One click, and the deploy proceeds.

Two rows cannot be cleared that way. `services.js` refuses to toggle a `core`
row (400) or an `admin_only` one (403), so a stale row carrying either flag
has to be cleared in D1 directly:

```bash
npx wrangler d1 execute "$(cd tofu/control-plane && tofu output -raw d1_database_name)" \
  --remote --command "DELETE FROM services WHERE name = 'the-stale-name'"
```

**Still on a branch:** do **not** disable it — the branch deploy reads the
enabled set from D1, so disabling it is what makes the branch deploy leave it
out. Deploy the branch with it enabled:

```bash
gh workflow run spin-up.yml --ref feat/my-branch
```

And if the stack is brand new, it has no D1 row yet, so there is nothing to
enable: `services.js` rejects a toggle for a name D1 does not have. The first
branch deploy is what registers it — disabled, since it is not `core`. So the
sequence for a new branch stack is **deploy, enable, deploy again**.

Worth knowing what this replaced, because the old behaviour is easy to walk
back into. Before the guard, an unknown name was dropped in silence: the
generator walks `services.yaml` rather than the enabled list, so the name was
never visited. The deploy reported success and the stack simply was not there,
with nothing in any log mentioning it
([#911](https://github.com/stefanko-ch/Nexus-Stack/issues/911)).

## Cloudflare resources left behind after a lost state

`tofu destroy` — and therefore `Destroy All` — reaches exactly what is in the
OpenTofu state. If the state was lost, or a resource was removed from it while
the Cloudflare object survived, the object stays: a **D1 database** and the
**Access applications** for the domain are the two that occur in practice. They
cost nothing, but they collide with the next deploy, because the names are
derived from the domain and are therefore already taken.

Nothing removes them automatically, by design — a job that deletes Cloudflare
resources by name is not something to run on a schedule. The break-glass tool
is a script you run yourself:

```bash
scripts/cleanup-orphaned-resources.sh
```

It needs **three** values — `TF_VAR_cloudflare_api_token`,
`TF_VAR_cloudflare_account_id` and `TF_VAR_cloudflare_zone_id` — and reads
each from the environment, from a local `.env`, or from the repository's
GitHub secrets via `gh`. The zone id is the one that is easy to forget, and
without it the script stops at `Required environment variables not set!`
before deleting anything; it is what the Access-application lookup is scoped
to. It continues past a failure and exits non-zero at the end, so one broken
delete does not hide a second orphan.

**What it actually deletes is narrower than the name suggests**, and worth
knowing before you rely on it:

| Resource | How it is selected |
|---|---|
| One D1 database | exact name `nexus-<domain-with-dashes>-db`, with the domain read from `tofu/stack/config.tfvars` |
| One Access application | exact domain `control.$TF_VAR_domain` — the Control Plane's, not the per-service ones |

Two consequences of that. Run it from a checkout whose `config.tfvars` carries
the right domain: without the file the prefix falls back to a bare `nexus`, and
it then looks for a database named `nexus-db` that does not exist. And export
`TF_VAR_domain`, or the Access lookup becomes `control.unknown` and matches
nothing — silently, because finding no orphan is also a valid outcome.

Access applications for individual services are **not** covered. Those are
recreated on every spin-up anyway, so a stale one is replaced rather than
colliding; the Control Plane's is the one that outlives a lost state.

**Check what it would hit before running it**, since deletion is not
reversible:

```bash
# D1 databases in the account, with the prefix this domain produces
npx wrangler@4.129.0 d1 list
```

A workflow of the same name existed until #902 and was removed: it was a
second, unused implementation of this script's job, and it installed its
dependencies with `sudo apt-get`, which no longer works on every runner this
project targets.

## A long step and a dropped SSH session

Some steps must not depend on the SSH session that started them:

- the ones that run for minutes: starting the stacks (`compose-up`), the restore
  from R2 during a spin-up, and the snapshot to R2 during a teardown (#972, #941)
- the ones that are short but cannot simply be run again: setting up Infisical's
  admin account (`infisical-provision`, #1052) and pushing the secrets to it
  (`infisical-bootstrap`)

A dropped session used to fail such a run with `rc=255` and leave the stack half
set up while the server carried on.

These steps now run **detached**. The script is started on the server
independently of the session, writes its output and exit status to a directory
under `/run/nexus-deploy/`, and the pipeline polls for the result over short SSH
calls. A dropped call is retried; the step fails with a transport error only
when the server stays unreachable for ten minutes in a row.

If a run does end that way, the script may still be running on the server. Look
there before starting anything again:

```bash
ssh nexus 'ls -la /run/nexus-deploy/*/ 2>/dev/null'
ssh nexus 'tail -n 50 /run/nexus-deploy/*/out' | sed -E 's/token=[^ ]+/token=<redacted>/'
```

The `sed` is there because the output of `infisical-provision` contains the
Infisical token. It is base64-encoded, which is not encryption.

A directory holding `rc` belongs to a script that has finished, and `rc` is its
exit status. The directories are on tmpfs, so a reboot clears them, and a run
that polled through such a reboot reports that the script ended without leaving
an exit status.

## A rebuild teardown fails during the snapshot

**Symptom.** `teardown.yml` fails in the step *Snapshot persistent state to
R2*, for example with `client_loop: send disconnect: Broken pipe` when the
runner's SSH session drops. The server is still up, and the stacks the snapshot
stops — those in `_STANDARD_STOP_COMPOSE_FILES` in `src/nexus_deploy/s3_restore.py`,
such as Forgejo, DuckDB and the notebook stacks — show as exited.

**What happened.** The snapshot dumps the databases, then stops those stacks,
then uploads. `tofu destroy` runs only after the upload is verified, so a
failure in between leaves the server and its data in place. `latest` in R2
still points at the previous complete snapshot, or at the new one if the
script on the server finished after the connection dropped.

**What to do.** Dispatch the teardown again. Its snapshot:

- waits until the earlier run's script on the server has finished, if it is
  still going, instead of racing it for `latest`;
- starts every stack the earlier attempt stopped, and waits for their
  databases before dumping, so a retry dumps the same databases a first
  attempt would (#937);
- stops with an error rather than skipping a database container that exists
  but will not run.

**On a version without #937**, a retry skipped the stopped databases as "not
deployed" and still pointed `latest` at the result. Start the stopped stacks
first, in each affected stack directory:

```bash
ssh nexus 'cd /opt/docker-server/stacks/forgejo && docker compose start'
```

Do not use a spin-up for this unless `/mnt/nexus-data/.nexus-restored` exists
on the server (`ssh nexus 'ls /mnt/nexus-data/.nexus-restored'`). Without that
marker, a spin-up with persistence on restores R2 over the server's newer
data.

## A teardown warns "Old R2 snapshots not deleted"

**What happened.** The new backup is complete and the teardown went on. Afterwards
it deletes old backups from the R2 bucket, and that part did not finish. Nothing
the next spin-up needs is affected.

**What to do.** Usually nothing: the next teardown tries again. If the warning
returns every time, read the lines after `deleting old snapshots` in the step
*Snapshot persistent state to R2*. When the script could not tell which backups are
safe to delete, it says `deleting nothing`. Otherwise it names the backup it stopped
at, which may be partly deleted by then: do not restore from that one.

## General Tips

### SSH Access Issues

If you get "Operation timed out" when trying to SSH:
1. Ensure `cloudflared` is installed: `brew install cloudflare/cloudflare/cloudflared` (macOS) or download from [Cloudflare](https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/install-and-setup/installation/)
2. Your SSH config should include `ProxyCommand cloudflared access ssh --hostname %h`
3. You'll need to authenticate via browser (email OTP) on first connection

For "Connection timed out during banner exchange", see
[SSH Access](./ssh-access.md#connection-timed-out-during-banner-exchange).

### Checking Service Status

View running containers:
```bash
ssh nexus "docker ps"
```

View logs for a specific service:
```bash
ssh nexus "docker logs SERVICE_NAME --tail 100"
```

Check if firewall override files exist:
```bash
ssh nexus "ls -la /opt/docker-server/stacks/*/docker-compose.firewall.yml"
```

### Re-deploying After Configuration Changes

After making changes in the Control Plane (firewall rules, service toggles):
1. Run `gh workflow run spin-up.yml` to apply changes
2. Wait for deployment to complete (~5-10 minutes)
3. Verify changes with `ssh nexus "docker ps"` or check service URLs

Infrastructure settings are repository secrets and variables, under **Settings → Secrets and variables → Actions**. The [Setup Guide](./setup-guide.md) lists them under "Configure GitHub Secrets". There is no file to edit and commit: `tofu/stack/config.tfvars` is generated by the workflow from those values on every run, and it is gitignored.

Changing a value is not always enough on its own:

- **Server type or location.** A spin-up against a running server does not apply them: OpenTofu ignores changes to `server_type` and `location` on an existing server. The server has to be torn down and re-created. Follow [Server Resize](./server-resize.md).
- **Domain.** Do not change `DOMAIN` on an existing deployment with these steps. Resource names, including the Control Plane's D1 database, are derived from the domain, so a spin-up under a new domain looks for a database that does not exist.
