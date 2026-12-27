# Nexus-Stack - Agent Instructions

## Language

**Always respond and generate code in English**, even if the user writes in German or another language. This includes:
- Code comments
- Variable/function names
- Commit messages
- Documentation
- README content

## Emoji Usage

**Use emojis sparingly and only where they add value:**
- Avoid excessive emojis in commit messages, PR descriptions, and documentation
- Use emojis only when they improve readability or highlight important sections
- Prefer clear, descriptive text over emoji-heavy content
- In code comments: Use emojis only for visual markers (e.g., `// ⚠️ Warning:` or `// ✅ Success`)
- In documentation: Use emojis sparingly in section headers or callouts

## No Advertising or Branding

**NEVER add advertising or branding footers to any content:**
- NO "Generated with Claude Code" or similar footers in PRs, Issues, or documentation
- NO links to Anthropic, Claude, or any AI tool providers
- NO promotional language or branding
- NO `Co-Authored-By` trailers in commit messages (e.g., `Co-Authored-By: Claude ...`)
- The user pays for the service and should not see advertising in their project content
- Keep all content professional and focused on the technical task at hand

## Project Overview

Nexus-Stack is an **open-source infrastructure-as-code project** that provides one-command deployment of Docker services on Hetzner Cloud with Cloudflare Zero Trust protection. It achieves **zero open ports** by routing all traffic through Cloudflare Tunnel.

**Target users**: Developers who want to self-host Docker applications securely with minimal effort.

## Tech Stack

- **Infrastructure**: OpenTofu (Terraform-compatible)
- **Cloud Provider**: Hetzner Cloud
- **Security**: Cloudflare Zero Trust, Cloudflare Tunnel, Cloudflare Access
- **Containers**: Docker, Docker Compose
- **OS**: Ubuntu 26.04 LTS (x86 `cx43` servers; see the stack-addition notes for the ARM history)
- **Shell**: Bash scripts
- **Build Tool**: Make

## Project Structure

```
Nexus-Stack/
├── Makefile                    # Main entry point - all commands here
├── README.md                   # User documentation
├── CLAUDE.md                   # Agent instructions (this file)
├── AGENTS.md                   # Deprecated stub, points at CLAUDE.md
├── services.yaml               # Service metadata (subdomain, port, description, image)
├── .github/
│   ├── actions/               # Composite actions shared by the workflows
│   │   └── nexus-config-tfvars/ # Generates tofu/stack/config.tfvars
│   └── workflows/             # GitHub Actions workflows
│       ├── initial-setup.yaml  # Initial setup (triggers Control Plane + Spin Up)
│       ├── setup-control-plane.yaml # Setup Control Plane only
│       ├── spin-up.yml         # Spin-up workflow (re-deploy after teardown)
│       ├── teardown.yml        # Teardown workflow (stops infrastructure)
│       ├── destroy-all.yml     # Destroy workflow (full cleanup)
│       ├── update-from-upstream.yml # Moves a torn-down instance to a release
│       ├── release-gate.yml    # Lifecycle test of the proven stacks (spin-up, teardown, spin-up)
│       ├── stack-image-builds.yaml # PR check: builds changed stack images, runs image-test.sh
│       └── release.yml         # Release workflow
├── tofu/                       # OpenTofu/Terraform configuration
│   ├── backend.hcl             # Shared R2 backend configuration
│   ├── config.tfvars.example.dev   # Template for local dev (not for production)
│   ├── stack/                  # Server, tunnel, services state
│   │   ├── main.tf             # Core infrastructure (server, tunnel, DNS)
│   │   ├── variables.tf        # Input variable definitions
│   │   ├── outputs.tf          # Output definitions
│   │   └── providers.tf        # Provider configuration
│   └── control-plane/          # Control Plane state (separate)
│       ├── main.tf             # Pages, Worker, D1, Access
│       ├── variables.tf        # Input variable definitions
│       ├── outputs.tf          # Output definitions
│       └── providers.tf        # Provider configuration
├── stacks/                     # Docker Compose stacks (one folder per service)
│   └── <service>/docker-compose.yml
├── control-plane/              # Control Plane (Astro + Cloudflare Pages)
│   ├── src/                    # Astro source files
│   │   ├── layouts/Layout.astro  # Shared layout (header, footer, nav)
│   │   ├── components/         # Reusable Astro components (Header, Toast)
│   │   ├── pages/              # Page routes (index, stacks, database, etc.)
│   │   ├── lib/categories.ts   # Shared category constants
│   │   └── styles/global.css   # Global styles
│   ├── public/                 # Static assets (logo)
│   ├── functions/api/          # Cloudflare Pages Functions (API endpoints)
│   ├── worker/                 # Scheduled teardown Worker
│   │   └── src/index.js        # Worker logic (deployed via Terraform)
│   ├── astro.config.mjs        # Astro configuration
│   ├── package.json            # Dependencies (astro)
│   └── schema.sql              # D1 database schema
├── scripts/
│   ├── init-r2-state.sh        # R2 bucket + credentials setup
│   ├── setup-control-plane-secrets.sh  # Control Plane secrets setup
│   └── check-control-plane-env.sh
│   # Note: deploy.sh removed in Phase 4c (#505) — replaced by
│   # `python -m nexus_deploy run-pipeline`. spin-up.yml calls the
│   # Python entrypoint directly.
└── docs/                       # Documentation (single source of truth for nexus-stack.ch)
    ├── CONTRIBUTING.md         # Contribution guidelines (GitHub-only, not synced)
    ├── concepts/               # Explanation layer: what the project is and why
    │   ├── index.md            # What is Nexus Stack? (start here)
    │   ├── architecture.md     # Control/execution/data planes, where state lives
    │   ├── lifecycle.md        # Teardown/spin-up, what survives
    │   ├── stacks.md           # What a stack is, catalogue vs desired state
    │   └── security-model.md   # Zero open ports, Access, credential separation
    ├── user-guides/            # End-user guides (students/participants using a Control Plane)
    │   └── control-plane.md    # Control Plane web UI walkthrough
    ├── admin-guides/           # Operator/self-hoster guides
    │   ├── setup-guide.md      # Initial infrastructure setup
    │   ├── updating.md         # Moving a stack to a newer release
    │   ├── optional-configuration.md # Auto-shutdown policy, LakeFS storage, Resend, Docker Hub
    │   ├── kestra-forgejo-flow-sync.md # How flows sync between Kestra and Forgejo
    │   ├── debugging.md        # Log inspection, systemd, Docker
    │   ├── ssh-access.md       # SSH via Cloudflare Tunnel
    │   ├── troubleshooting.md  # Common operational issues
    │   └── docs-website-sync.md # How these docs sync to nexus-stack.ch
    ├── stacks/                 # Per-service documentation (one .md per service)
    └── tutorials/              # Tutorials and walkthroughs
```

## Key Commands

**Deployment (via GitHub Actions only):**
```bash
gh workflow run initial-setup.yaml  # First-time setup
gh workflow run spin-up.yml         # Re-deploy after teardown
gh workflow run teardown.yml -f confirm=TEARDOWN    # Stop infrastructure
gh workflow run destroy-all.yml -f confirm=DESTROY  # Full cleanup
```

**One lifecycle.** `teardown.yml` backs up the covered stacks to R2 and
destroys the server; `spin-up.yml` builds a fresh one from `ubuntu-26.04`
and restores from R2. What survives is the list in `standard_targets()` in
`src/nexus_deploy/s3_restore.py`, and nothing else.

A second pair, `spin-up-snapshot.yml` / `teardown-snapshot.yml`, imaged the
disk at Hetzner and was chosen by the D1 config key `lifecycle_mode`. It was
removed: it saved a minute or two per spin-up and cost a coupling between
the image and the generated credentials, a disk size that only grew, and
Hetzner's per-account snapshot limit. What is left of it, on purpose:

- `snapshot-purge` in `destroy-all.yml` (module `hetzner_snapshot.py`), so
  an instance can still delete the images it made;
- `DELETE FROM config WHERE key = 'lifecycle_mode'` in
  `control-plane/schema.sql`, and a test that a leftover row of any value
  still dispatches `teardown.yml`;
- the "upgrade" section in `docs/admin-guides/updating.md`, and
  `docs/proposals/0002-hetzner-disk-snapshots.md`, marked withdrawn.

Do not bring a disk-image path back without reading why it went: the
credential coupling is the part that bit. A data path that must survive a
teardown belongs in `standard_targets()`.

**Debugging Tools (local, requires SSH):**
```bash
ssh nexus                          # SSH into server via Cloudflare Tunnel
ssh nexus "docker ps"              # Show running containers
ssh nexus "docker logs <service>"  # View container logs
```

> ⚠️ **Note:** Deployment is only supported via GitHub Actions workflows.

## Development Guidelines

### Code Style

- **Terraform/OpenTofu**: Use 2-space indentation, descriptive resource names with `${local.resource_prefix}` prefix
- **Bash scripts**: Use `set -e`, include colored output with emoji for user feedback
- **Docker Compose**: Service containers join `app-network` (external) and use `restart: unless-stopped`; what only its own stack uses, such as a database, stays on an internal network (see "Docker Network")
- **Comments**: Use section headers with `# =====` separators for major sections

### Security Principles

1. **Never commit secrets** - API tokens, passwords go in `config.tfvars` (gitignored)
2. **Zero open ports** - All traffic through Cloudflare Tunnel, no direct SSH
3. **Cloudflare Access** - All services behind email OTP authentication by default
4. **Minimal permissions** - Cloudflare API tokens should have only required permissions
5. **Centralized secrets** - All service passwords generated by OpenTofu, pushed to Infisical
6. **NEVER print secrets to logs** - This is CRITICAL for public repositories:
   - Never `echo` passwords, tokens, API keys, or secrets
   - Never print API responses that may contain tokens
   - Never include credentials in error messages
   - Use `(from Infisical)` or `Credentials available in Infisical` instead
   - Always use `::add-mask::` in GitHub Actions for dynamic secrets
   - Bad: `echo "Password: $ADMIN_PASS"`
   - Good: `echo "Credentials available in Infisical"`

### Error Handling Principles

**NEVER silently swallow errors in critical operations.** This is especially important for infrastructure destruction and deployment.

1. **Critical operations must fail loudly:**
   - Infrastructure destroy commands (Terraform/OpenTofu)
   - Resource deletion operations
   - Deployment steps that affect running services

2. **Bad patterns to AVOID:**
   ```bash
   # BAD - hides all errors, workflow stays green even on failure
   tofu destroy -var-file=config.tfvars -auto-approve 2>/dev/null || echo "No state"

   # BAD - suppresses errors, continues on failure
   tofu destroy -var-file=config.tfvars -auto-approve || echo "Failed"
   ```

3. **Good patterns to USE:**
   ```bash
   # GOOD - fails workflow on error with clear message
   if ! tofu destroy -var-file=config.tfvars -auto-approve; then
     echo "❌ ERROR: Failed to destroy infrastructure"
     echo "   Resources may still be running - check logs above"
     exit 1
   fi
   echo "✅ Infrastructure destroyed successfully"
   ```

4. **When `|| echo` is acceptable:**
   - Reading optional configuration values: `tofu output -raw optional_value 2>/dev/null || echo ""` — only where "could not read it" and "not set" may lead to the same thing (see 7)
   - Checking if resources exist: `ssh-keygen -R "$HOST" 2>/dev/null || true`
   - Logging operations that shouldn't break the flow: `echo "..." >> "$LOG_FILE" 2>/dev/null || true`

5. **Why this matters:**
   - Silent failures can leave infrastructure running → unexpected costs
   - Users need clear feedback when operations fail
   - Green checkmarks on failed workflows are misleading and dangerous
   - Errors provide critical debugging information

6. **The failure indicator is the exit status — never a by-product.**
   `|| true` is the obvious version. This is the version that survives
   review, because it looks careful:

   ```bash
   # BAD - the message doubles as the flag
   SAVE_ERROR=""
   if ! OUTPUT=$(printf '%s' "$VALUE" | gh secret set KEY 2>&1); then SAVE_ERROR="$OUTPUT"; fi
   if [ -z "$SAVE_ERROR" ]; then : "continue as if it worked"; fi
   ```

   A command that exits non-zero while writing nothing to either stream
   leaves `SAVE_ERROR` empty, and the failure becomes indistinguishable
   from success. Keep status and message in separate variables
   (`SAVE_FAILED` / `SAVE_ERROR`), and print `${SAVE_ERROR:-(no output)}`
   so the silent case still says something. The snippet pipes the value
   in rather than passing `--body "$VALUE"`: `gh secret set` reads from
   standard input when `--body` is omitted, keeping the secret out of the
   process argument list — the same rule the service hooks follow.

   Two relatives of the same bug:
   - **A success message outside the success branch.** `cmd || true`
     forces the compound status to zero, hiding the failure from `set -e`
     and from any later check — and an unconditional `echo "✅ done"` then
     states the opposite of what happened. The success line belongs inside
     the zero-status branch.
   - **Validating the container, not the content.** That a credentials
     file *exists* is not that its values are usable. Handed an empty
     string, `gh secret set` stores an empty secret and exits zero, so the
     step reports success for something nothing downstream can use. Test
     the value, not just the file.

7. **Reading a value is also a status.** This one looks like a default, not like
   a decision:

   ```bash
   # BAD - "the lookup failed" becomes "it does not exist"
   DB_NAME=$(tofu output -raw d1_database_name 2>/dev/null || echo "")
   if [ -z "$DB_NAME" ]; then
     echo "skipping"; exit 0
   fi

   # GOOD - the two cases stay apart
   if ! DB_NAME=$(tofu output -raw d1_database_name); then
     echo "❌ Could not read the database name"; exit 1
   fi
   ```

   The bad form was found in `teardown.yml` (#1072). What it skipped was the
   reset that closes the firewall for the next spin-up, on a green run. Look
   hardest when the empty case *skips a safety step*: there the swallowed error switches the
   guard off instead of merely misreporting.

   Two ways to keep the bug after removing the `|| echo ""`:
   - **A pipeline reports only its last command.** GitHub's default shell runs
     without `pipefail`, and `jq` exits zero on empty input, so
     `VALUE=$(curl … | jq -r '.thing')` succeeds when `curl` failed. Capture the
     response first, check it, then parse it and check that too.
   - **A guard that passes is not a guard that covers.** `has("format_version")`
     shows that a document is a state file. It says nothing about the shape the
     next expression reads, which can still fail.

### Claims must be verifiable — especially in error messages

Code gets executed; prose does not. Sentences about system behaviour drift
silently, and the place they hurt most is a failure message, which someone
reads while something is already broken.

**Before writing any claim about what the system does — in an error message,
a recovery instruction, a PR description, an issue, or a guide — point at the
code that makes it true.** A search locates the relevant code; it does not
establish the claim. Read the path you found: branch conditions, exit-status
handling, retries, and what the caller does with the result are all invisible
to `grep`. If it cannot be checked in that moment, write the uncertainty
instead: *"this step cannot determine which"* is a better message than a
confident wrong one.

The recurring shapes, all observed in this repo:

| Claim | What to check first |
|---|---|
| "X was already deleted / saved / created" | Does that operation *discard its exit status* — `\|\| true`, `\|\| echo …`, or an unchecked call? Then it is best-effort and you cannot assert it. `2>/dev/null` alone does not qualify: it hides the diagnostic, not the status. |
| "the next run takes path Y" | Read the condition that selects the path. In `setup-control-plane.yaml` that is `check_r2`, which needs **both** R2 secrets — an incomplete pair takes the first-time path. |
| "nothing is left behind" | Does the cleanup verify its own result, or only attempt it? |
| A doc quoting an error string | Does the code print it verbatim? Two code paths with near-identical wording means a log search finds only one. Make the messages identical rather than documenting both. |
| "this test / run covers X" | Trace it. A rebuild spin-up does not exercise a restored Postgres data directory, because `s3_restore` persists that database as a `pg_dump`, not as a filesystem tree. |
| A **success** line: "X is set / scoped / configured" | Does this step read that? A status message may only name state the same step inspected. Twice in one PR a Cloudflare check reported a permission scope no workflow can read, then a fallback token it never tested for — both true-sounding, both unknowable there. |

**The rule covers success messages, not only failures.** A green line is read
less carefully than a red one, which makes a wrong one worse rather than
better: `✅ scoped to what it needs` reassures about permissions the runner
cannot see, and `falls back to X` names a secret the step never checked exists.
Both survived review once and were caught the second time. If a status line
mentions something the step did not read, either read it or drop the mention.

**A mutation test proves nothing until the mutation reaches the code.** Break
the behaviour deliberately, and confirm the test fails *for that reason* — a
mutation that silently fails to apply, or that lands on a branch the test never
executes, looks exactly like a passing test with a gap. Both happened here: one
replacement string did not match after escaping, and one changed a `docker`
invocation the rendered script never emits for that target, because
`force_recreate` is false. Neither test was weak, but both would have been
reported as missing coverage — and the first one was, before it was checked.

**Never report an action as done before its tool call has returned.** Write the
sentence after the result, not while planning the call — a wrong "I have
updated the issue" cannot be caught by tests, reviewers, or CI, only by the
user going to look.

**When copying an adjacent pattern, audit it once.** Consistency is right in
this repo, but copying transfers defects too: `SAVE_ERROR`-as-flag came from a
sibling step, and `|| echo "000"` — which doubles curl's own transport code into
the six-character `000000` — is still the house style throughout
`src/nexus_deploy/services.py`. Ask why the original looks that way. There it is
harmless, because the value is only compared against a success code; in a hook
that *prints* the code or branches on it with `case`, it is not. The answer
usually reveals that your case differs.

### Tools in lifecycle workflows

The lifecycle workflows also run on a Forgejo runner whose job image is
`node:22-bookworm`: root, no `sudo`, no `jq`, no AWS CLI (#884). So a
lifecycle job installs every tool beyond that image in an earlier step:
OpenTofu with `.github/scripts/install-opentofu.sh`; jq, cloudflared and the
AWS CLI with `.github/scripts/install-tool.sh <tool>`; uv with
`astral-sh/setup-uv`. PyYAML comes from the project environment, whose
`.venv/bin` goes onto `PATH` after `uv sync`. Never `sudo`, never `apt-get`.
`tests/unit/test_job_toolchain.py` enforces it, and
`docs/stacks/forgejo-runner.md` lists what the image contains.

### Actions are pinned to a commit

Every `uses:` of another repository names a full commit SHA with its version
behind it: `uses: actions/checkout@<40 hex> # v5.1.0`. One version per action
across the tree. `tests/unit/test_action_pins.py` enforces both, and that the
server's cloudflared matches the runner's. Dependabot
(`.github/dependabot.yml`) opens one pull request a month with newer versions;
before merging one that touches a lifecycle workflow, check that
data.forgejo.org has the new commits (`docs/stacks/forgejo-runner.md`).

### Shell that runs on the server: `mkdir`, `tail` and friends are not GNU

Ubuntu 26.04 ships the Rust coreutils (uutils) under the usual names; the
GNU ones are still installed, prefixed `gnu` (`gnutail`, `gnumkdir`). Two
differences have already broken code here, both measured in `ubuntu:26.04`
against `ubuntu:24.04`:

- **`mkdir` is not a lock.** Two racing `mkdir` calls on one path both
  exited zero in 111 of 300 rounds; GNU never did. Take a lock with the
  shell itself: `( set -C; : > "$lock" ) 2>/dev/null`.
- **`tail -c N` reading a pipe keeps the right end but often far more than
  N.** `gnutail -c N` holds the limit.

The Forgejo job image (`node:22-bookworm`) is Debian with GNU coreutils, so
a test of server shell that passes there, or on a 24.04 runner, says nothing
about the server. `tests/unit/test_remote_detached_real_shell.py` only caught
both once GitHub moved `ubuntu-latest` to 26.04.

### Stack Tiers: core / proven / best-effort

Every stack is in one tier (#712, `docs/concepts/stacks.md#what-each-tier-promises`):

- **core** — `core: true`. Always deployed.
- **proven** — `tier: proven` in `services.yaml`: code-server, Kestra, Marimo, Spark, the stacks courses run on. Promised to work on every release across a teardown and restore. `release-gate.yml` runs that cycle with a `lifecycle-probe.sh` per proven stack (#712); it is started by hand, not yet a required check, so running it before a release is a manual step.
- **best-effort** — no `tier` field. Everything else.

What that means for work in this repo:

- **Issues about a core or `proven` stack come first.** When choosing what to fix next, or triaging, rank them above everything that only touches best-effort stacks. Label them `tier:proven`.
- **A change to a `proven` stack is not done until it survived a teardown and spin-up** with something a user made in it, not just a healthy container. Say in the PR whether that ran.
- **Exact pins only** for core and `proven` (see "Pin Docker image versions" above).
- **A `proven` stack that builds its own image ships `stacks/<name>/image-test.sh`.** The pull-request check `stack-image-builds.yaml` builds every stack image a PR touches and runs that script inside it, so a pin that does not resolve fails the PR instead of a spin-up. It proves the image, not the running service: the teardown and spin-up above still applies. `tests/unit/test_stack_image_builds.py` enforces the script.
- **A `proven` stack ships `stacks/<name>/lifecycle-probe.sh`** with `create` and `verify`: one artefact made through the stack's own interface, then checked after a teardown and spin-up. `tests/unit/test_release_gate.py` fails without it.
- **Adding a stack to `proven` is a decision, not a field edit:** it adds to what every release has to test, and the set must fit on one server. `test_proven_services_are_the_documented_set` makes it explicit.

### Service Account Naming Convention

All service accounts MUST use the `nexus-` prefix to prevent default username guessing:
- Database users: `nexus-postgres`, `nexus-kestra`, `nexus-infisical`, `nexus-hoppscotch`, `nexus-soda`, `nexus-meltano`
- Service admin accounts: `nexus-redpanda`, `nexus-rustfs`
- NEVER use default names like `admin`, `postgres`, `root`, or the service name alone
- Application admin usernames use the configurable `$ADMIN_USERNAME` variable (from `variables.tf`)
- **Exception: a name the product fixes.** Some products create their first account under a name no setting changes (`admin` in Druid, `datahub` in DataHub). Keep that name, generate its password, and say in a comment next to it that the product fixes the name.

### Adding New Stacks

When adding a new Docker stack, **all locations must be updated**:

1. **Verify image compatibility BEFORE creating the stack:**
   - Nexus-Stack defaults to **x86 servers (`cx43`, Intel-shared, 8 vCPU / 16 GB RAM / 160 GB) in `hel1`** since 2026-05. Switched permanently from ARM (`cax31`) for two reasons:
     (a) Hetzner ARM EU capacity has been unavailable for an extended period, and
     (b) Hetzner's pricing flipped — ARM is now ~40% more expensive than equivalent x86 (was ~50% cheaper at project start).
     Bumped from `cpx32` (AMD, 4 vCPU / 8 GB) to `cx43` later in 2026-05 because the workload of dozens of Docker stacks (JVM-heavy services + Postgres + DuckDB) sustains better with the larger Intel box, and the price delta is small enough to be cost-optimized for the use case.
   - **Required:** the image must support `linux/amd64`. Check via:
     ```bash
     docker manifest inspect <image>:<tag> | grep -A5 architecture
     ```
   - **Strongly preferred:** also support `linux/arm64`. Multi-arch images keep the door open for an easy ARM revert if Hetzner's pricing flips back, and let contributors test locally on Apple Silicon without an emulator.
   - **If only one arch is listed and it's not amd64:**
     - Option A: Find an alternative upstream image with amd64 support
     - Option B: Create a custom Dockerfile from a multi-arch base (`python:3.11-slim`, `debian:bookworm-slim`, `node:lts-slim`) so the rebuilt image works on both arches
     - Option C: Use `docker buildx` with `--platform linux/amd64,linux/arm64`
   - **Example (Soda Core):** Official image only supports amd64 → custom Dockerfile with `python:3.11-slim` + `pip install soda-core-postgres` (the pip-on-multi-arch-base pattern produces an arch-correct build automatically).

2. **Check for port conflicts:**
   - **CRITICAL:** Before assigning ports, check that they are not already in use by other services
   - Search all existing ports in services.yaml:
     ```bash
     grep -E "^\s+(port:|[a-z-]+:) [0-9]+" services.yaml | awk '{print $2}' | sort -n
     ```
   - If a port conflict exists, choose different ports (both for web UI and tcp_ports)
   - **Common conflicts:**
     - Garage uses 3900 (S3) and 3909 (Web UI)
     - PostgreSQL uses 5432
     - Redis uses 6379
   - Use Docker port mapping if the service requires specific internal ports:
     ```yaml
     ports:
       - "9002:9001"  # Host port 9002 → Container port 9001
     ```

3. **Pin Docker image versions:**
   - **CRITICAL:** Always use specific version tags, NOT `latest`
   - **Exception:** Only use `latest` for non-critical standalone tools (drawio, it-tools, wetty, jupyter, adminer, excalidraw, evidence). Common property: presentation-layer or dev-tool, no persistent state beyond cache; upstream publishes no semver tags (only `:latest`), so digest pinning would still require manual update on every refresh and offers no real predictability win.
   - **Core and `proven` stacks pin harder:** one exact release (`v2.0.8`, `17.11-alpine`), never a line (`v2.0`, `17-alpine`). For a stack with its own `Dockerfile` that includes the `FROM` base and every Python package (`==`, or a lock file installed with `-r`). See the tiers below; `tests/unit/test_stack_conventions.py` enforces it.
   - **Pin versions for:**
     - All data storage services (databases, object storage, data lakes)
     - Services with persistent state or databases
     - Services that are part of data pipelines
   - **How to find stable versions:**
     - Check Docker Hub tags page for the image
     - Use GitHub releases page for official version numbers
     - Prefer stable releases over alpha/beta (exception: if only alpha exists, pin to specific alpha version)
   - **Example pinned versions:**
     ```yaml
     # Good - pinned version
     image: "treeverse/lakefs:1.73.0"

     # Bad - unpredictable updates
     image: "treeverse/lakefs:latest"
     ```
   - Update both `services.yaml` and `stacks/*/docker-compose.yml` with the same version

4. **Create the Docker Compose file:**
   - Create `stacks/<stack-name>/docker-compose.yml`
   - Use unique port (verified in step 2)
   - Put the service container on `app-network` (external: true), and what only this stack uses on an internal network (see "Docker Network")
   - Add descriptive header comment with service URL
   - **IMPORTANT: Each stack should have its own dedicated resources (database, Redis, etc.)**
     - Do NOT share databases between stacks (e.g., don't use the shared PostgreSQL for new stacks)
     - Each service requiring a database should include its own database container in the compose file
     - Use internal networks (e.g., `<service>-internal`) to isolate service-specific resources
     - Example: Meltano has `meltano-db`, Soda has `soda-db`, each independent
   - **`docker compose config` must accept the file.** `tests/unit/test_compose_config.py` runs it over every stack with the `.env` files the deploy renders, and checks that each variable without a fallback is provided, that a service has `restart: unless-stopped` (a one-shot `"no"` or `on-failure:N`), and that it joins a network that will exist. It needs no Docker daemon, starts nothing, and skips locally without the compose plugin; CI fails without it.
   - **A one-shot setup container is named `<service>-init`** (an admin account, a bucket, a namespace), unless the main service `depends_on` it with `condition: service_completed_successfully`. compose-up waits for every `-init` container of a stack and fails the stack when one exits non-zero, uses up its `on-failure` restarts, or is still running after 420 s (#976). Under another name a failing setup leaves the stack green and the credentials in Infisical matching no account. `tests/unit/test_compose_init_containers.py` enforces the name.

5. **Register the service in services.yaml:**
   - Add to `services` map in `services.yaml` (root directory)
   - Use matching port number from docker-compose.yml
   - Use pinned image version from step 3
   - No `enabled` field needed - D1 manages runtime state
   - **Every `support_images` key must be globally unique, and must never
     equal a service name.** `tofu output image_versions` merges *every*
     stack's `support_images` into one flat map, and the orchestrator
     renders each key as `IMAGE_<KEY>` (hyphens to underscores,
     uppercased). Two stacks sharing a key therefore retag each other.
     And because support images are merged **after** the primary images,
     and Terraform's `merge()` lets the later argument win, a key equal to
     a service name silently overrides that service's own image.

     **Prefixing with the stack name is how you guarantee both**, and is
     what to reach for by default: `myservice-postgres`, never `postgres`.
     Some existing keys are unprefixed but unique — `grafana` owns
     `prometheus` and `loki`, `openmetadata` owns `ingestion` — which is
     fine and not worth churning. A generic word for a component that other
     stacks might also want (`postgres`, `redis`, `web`, `worker`) is not.

     This is not hypothetical: nineteen stacks shared the key `postgres`,
     so `IMAGE_POSTGRES` resolved to whichever the merge landed on last
     and the shared `postgres` stack ran 16-alpine while its own entry
     said 17-alpine. Fixed in #715. `tests/unit/test_stack_conventions.py`
     enforces exactly the two rules above — uniqueness and no shadowing —
     rather than the prefix itself, so it fails on a new collision without
     flagging the unprefixed-but-unique keys that already exist.

6. **Update README.md:**
   - Add one stack badge under `## Stacks (N)` on a line of its own, linked to the stack's website — or to its page in `docs/stacks/` when it has no website of its own (Forgejo Runner, Git Proxy)
   - Keep the badges sorted by name, ignoring case
   - Update the number in the heading `## Stacks (N)`; it is the number of directories in `stacks/`
   - Do not write the stack count anywhere else in the README, and put nothing between the badges: the README lists stacks as badges only, and descriptions live in `docs/stacks/README.md` (step 7)
   - `tests/unit/test_readme.py` enforces the order, the count, the heading and the badges-only block. It does not check where a badge links to.

7. **Update docs/stacks/:**
   - Create `docs/stacks/<stack-name>.md` with badge, description, and configuration details
   - Include port, subdomain, default credentials (if any), and special setup instructions
   - Add entry to the Docker Image Versions table in `docs/stacks/README.md`
   - Give the page a `title` in its frontmatter: it is the stack's display name in the catalogue and in the website's sidebar
   - Regenerate the stack catalogue in `docs/stacks/overview.md` with `uv run python -m nexus_deploy.stack_catalogue`. The table there is generated from `services.yaml` and is what nexus-stack.ch shows as "Stacks Overview"; never edit it by hand. `tests/unit/test_stack_catalogue.py` fails when it is stale

8. **Add admin credentials (if service has admin UI):**
   - Add `random_password.<service>_admin` resource in `tofu/stack/main.tf`
   - Add password to `secrets` output in `tofu/stack/outputs.tf`
   - Add auto-setup hook to `src/nexus_deploy/services.py` (the
     services-configure phase dispatch loop)
   - Add password to Infisical secrets push payload
   - Verify credentials are pushed to Infisical

**Badge format:**
```markdown
[![StackName](https://img.shields.io/badge/StackName-COLOR?logo=LOGO&logoColor=white)](https://stack-website.example)
```
That linked form is what the README takes. A stack's own page in `docs/stacks/` shows the badge without the outer link.
Find logos at [simpleicons.org](https://simpleicons.org/)

**Dev servers that check the `Host` header.** A stack served by vite (or
any origin that validates `Host`) answers `Blocked request. This host is
not allowed.` through the tunnel, because the header carries the public
hostname rather than the origin's own. Set `strict_host_check: true` on
the service in `services.yaml`; `tofu/stack/main.tf` then gives its
ingress rule an `origin_request` block rewriting the header to
`localhost:<port>`. Reach for this only when the origin offers no way to
allow the hostname directly — for Evidence it does not, because it
regenerates its vite config on every start. The flag is meaningless on an
`internal_only` service, which gets no ingress rule; the tfvars generator
and `tests/unit/test_stack_conventions.py` both reject that pairing.

**Example service entry (services.yaml):**
```yaml
portainer:
  subdomain: "portainer"       # → https://portainer.domain.com
  port: 9090                   # Must match docker-compose port
  public: false                # false = requires Cloudflare Access login
  description: "Docker container management UI"
  image: "portainer/portainer-ce:lts"
```

> **Note:** The `enabled` field is NOT in services.yaml - it's managed by D1 (Control Plane).
> Core services have `core: true` and are always enabled.

**Example password resource (in main.tf):**
```hcl
resource "random_password" "myservice_admin" {
  length  = 24
  special = false
}
```

**Example auto-setup (in `src/nexus_deploy/services.py`):**

Add an entry to the `_SERVICE_HOOKS` registry — the
`services-configure` phase dispatches each enabled service's hook in
one SSH round-trip. Hooks are pure-rendering functions: they produce
the bash that runs on the server. See existing hooks
(`_render_filestash_setup`, `_render_redpanda_setup`, etc.) for
the pattern + per-hook unit tests in `tests/unit/test_services.py`.

> **Note:** The `services.yaml` file defines service metadata (subdomain, port, image), while `stacks/` contains Docker Compose definitions. Both must be in sync. Runtime state (enabled/disabled) is stored in Cloudflare D1 and managed via the Control Plane.

### Sensitive Data Handling

- `*.tfvars` files are gitignored (except `*.example`)
- `terraform.tfstate` contains sensitive data - gitignored
- Never echo API tokens or secrets in scripts
- Use `sensitive = true` for Terraform variables containing secrets
- All service passwords are stored in Infisical after deployment

## Build & Validation

### Prerequisites Check
```bash
# Verify tools are installed
which tofu cloudflared docker
```

### Pre-commit hooks (REQUIRED before Python edits)

The repo ships a `.pre-commit-config.yaml` that runs `ruff format`,
`ruff check`, `mypy`, `shellcheck`, `actionlint`, and `gitleaks` on every commit.
**The hook is not active until installed locally** — fresh clones don't
get it automatically. Without it, formatter drift (e.g. long f-strings, set
comprehensions) lands on the branch, then CI fails on the `ruff format
--check` step with a "would reformat N files" error.

Install once per clone:
```bash
# If `core.hooksPath` is set redundantly (points at default), unset first:
git config --get core.hooksPath && git config --unset-all core.hooksPath
uv run pre-commit install
```

Verify it's wired up:
```bash
ls -la .git/hooks/pre-commit  # should exist and be executable
```

**The first run after installing takes minutes and looks like a hang.**
`actionlint` is a `language: golang` hook, so pre-commit builds it from
source, and when no `go` is on PATH it downloads a whole Go toolchain
first instead of failing — measured at 318 MB under `~/.cache/pre-commit/`.
Nothing needs installing by hand and every later run is ~0.2 s; just don't
interrupt the first one. Warm the cache deliberately if you'd rather not
meet it mid-commit:
```bash
uv run pre-commit run actionlint --all-files
```

**Don't rely on memory** — `ruff check` (which catches lint rules) and
`ruff format --check` (which catches whitespace/line-length drift) are
SEPARATE checks. CI runs both; running only `ruff check` locally will
miss formatter issues. The pre-commit hook is the only reliable gate.

If a commit must skip a hook (rare, document why):
```bash
SKIP=ruff-format git commit -m "..."
```

**When `gitleaks` stops a commit**, treat the finding as real until you have
looked at it. Remove a real secret from the commit, and replace it if it was
ever pushed. For a harmless value, `.gitleaks.toml` says how to except it. Never
`SKIP=gitleaks`.

### Test Infrastructure Changes
```bash
cd tofu && tofu plan -var-file=config.tfvars
```

### Validate Terraform Syntax
```bash
cd tofu && tofu validate
```

### Mandatory Testing

**Every change must be tested before committing.** This includes:
- `cd tofu/stack && tofu plan -var-file=config.tfvars` to verify infrastructure changes
- Deploy via GitHub Actions (`gh workflow run spin-up.yml`)
- Verify services are accessible via their URLs
- Check credentials are available in Infisical
- Test auto-setup worked (login with generated credentials)

### Testing Instructions for the User

**After making changes, ALWAYS provide clear testing instructions to the user:**

1. **Specify the testing method:**
   - Can the user test on the feature branch directly?
   - Is `gh workflow run spin-up.yml` sufficient, or does `initial-setup.yaml` need to be run?
   - Are there any special prerequisites or configurations needed?

2. **Include step-by-step instructions:**
   ```markdown
   ## Testing Instructions

   You can test this change on the feature branch:

   1. Push the feature branch to GitHub (if not already done)
   2. Run the spin-up workflow:
      ```bash
      gh workflow run spin-up.yml --ref feat/your-branch
      ```
   3. Wait for deployment to complete (~5-10 minutes)
   4. Verify the new service:
      - Access https://service.your-domain.com
      - Check credentials in Infisical
      - Test the main functionality
   5. Run teardown when done:
      ```bash
      gh workflow run teardown.yml -f confirm=TEARDOWN
      ```
   ```

3. **Mention if a full initial-setup is required:**
   - New Terraform resources (DNS, Tunnel, Access policies) → requires `initial-setup.yaml`
   - Only Docker/config changes → `spin-up.yml` is sufficient
   - Control Plane changes → may need `setup-control-plane.yaml` first

4. **Include verification steps:**
   - What should work after deployment?
   - Where to check logs if something fails?
   - What credentials are needed (and where to find them)?

**Example:**
```markdown
## How to Test

This adds a new internal-only service. You can test it with:

1. Push changes and run spin-up:
   ```bash
   gh workflow run spin-up.yml --ref feat/soda-stack
   ```

2. Wait for deployment, then SSH to the server:
   ```bash
   ssh nexus
   docker exec -it soda soda --version
   ```

3. Verify the database password is in Infisical under `soda_db_password`

No initial-setup needed since this is an internal_only service (no DNS/Tunnel changes).
```

## Debugging Best Practices

**When something doesn't work, think outside the box!**

### 0. Logs First, No Guessing (CRITICAL)

**NEVER speculate or make assumptions. Always check actual logs and facts first.**

When debugging any issue, follow this strict order:

1. **Check logs BEFORE forming any hypothesis:**
   - **GitHub Actions logs**: `gh run view <id> --log-failed` or `--log` with grep
   - **Container logs on server**: `gh run view <id> --log` and search for the service name, or SSH to server for `docker logs <container>`
   - **OpenTofu output**: Check the `Apply infrastructure` step for actual resource state
   - **Cloudflare Tunnel config**: Check the `Install Cloudflare Tunnel` step for ingress rules
   - Read the COMPLETE error message, not just the first line

2. **Verify actual state, don't assume:**
   - Check what env vars are actually set in the container (not what you think they should be)
   - Check if the container is actually running and healthy
   - Check the actual .env file content on the server
   - Check the actual Docker Compose file that was synced to the server
   - Confirm variable values are what you expect them to be

3. **Only after reading logs, analyze:**
   - What is the exact error message?
   - At what exact point does the flow fail?
   - What do the logs say happened vs. what should have happened?

4. **Consult documentation only for specific questions:**
   - "Is env var X supported in version Y?" → check the official docs
   - "What is the correct env var name?" → check the docs
   - Don't research broadly when the logs already tell you the answer

5. **Examples of what NOT to do:**
   - ❌ Researching "why might OAuth fail" without first reading the actual error log
   - ❌ Guessing "Cloudflare Access probably blocks this" without checking container logs
   - ❌ Assuming an env var works without verifying the version supports it
   - ❌ Making multiple speculative fixes without reading what the server actually reports

6. **Examples of proper debugging:**
   - ✅ "OAuth fails → check Woodpecker container logs → see exact error → fix based on what the log says"
   - ✅ "Container unhealthy → check `docker logs woodpecker-server` → see crash reason → fix"
   - ✅ "SSH fails → What IP is being used? → `2a01:4f8:xxxx::/64` → That's a network, not a host! → Fix: append `::1`"

**Rule: No fix attempt without first reading the relevant logs. Facts only, no speculation.**

### 1. Where to Find Logs

| Source | How to access | What it shows |
|--------|--------------|---------------|
| **GitHub Actions** | `gh run view <id> --log` | Full workflow output |
| **Failed steps only** | `gh run view <id> --log-failed` | Only failed step output |
| **Container logs** | SSH to server: `docker logs <container>` | Application-level errors |
| **Docker status** | SSH: `docker ps -a` | Container state (running/exited/unhealthy) |
| **Docker inspect** | SSH: `docker inspect <container>` | Full config, env vars, health check results |
| **Env file on server** | SSH: `cat /opt/docker-server/stacks/<service>/.env` | Actual env vars used |
| **Tunnel config** | grep for "Updated to new configuration" in workflow logs | Actual ingress rules |

### 2. Verify Infrastructure Configuration

Many issues stem from missing or misconfigured Terraform resources. Check:
- All required resources exist (not just the obvious ones)
- Resource dependencies are correctly configured
- Provider-specific requirements are met

### 3. Cloudflare-Specific Gotchas

| Service | Requirement | Common Mistake |
|---------|-------------|----------------|
| **Cloudflare Pages** | Requires `cloudflare_pages_domain` resource | CNAME alone is NOT enough for custom domains |
| **Cloudflare Tunnel** | Requires `cloudflare_tunnel_config` | Just creating tunnel doesn't route traffic |
| **Cloudflare Access** | Requires `cloudflare_access_application` | DNS + tunnel doesn't add authentication |

**Example: Cloudflare Pages Custom Domain**
```hcl
# CNAME record alone does NOT work!
resource "cloudflare_record" "control_plane" {
  name  = "control"
  type  = "CNAME"
  value = "${local.resource_prefix}-control.pages.dev"  # e.g., nexus-stefanko-ch-control.pages.dev
}

# You ALSO need this resource:
resource "cloudflare_pages_domain" "control_plane" {
  account_id   = var.cloudflare_account_id
  project_name = cloudflare_pages_project.control_plane.name
  domain       = "control.${var.domain}"
}
```

### 4. Debugging Workflow

1. **Check the logs** - Read them thoroughly, not just "it succeeded"
2. **Verify all resources exist** - Use `tofu state list` to check what was created
3. **Check provider documentation** - Understand ALL required resources
4. **Test the underlying service** - e.g., Pages works at `*.pages.dev` but not custom domain
5. **Only then consider client-side** - DNS cache, browser cache, etc.

### 5. Don't Assume - Verify

- Don't assume DNS propagation delay - use `dig` or `nslookup` to check
- Don't assume "it was created" means "it's configured correctly"
- Don't assume one resource handles everything - many services need multiple resources

## Common Patterns

### Resource Naming
All Hetzner/Cloudflare resources use `${local.resource_prefix}` prefix (derived from domain, e.g., `nexus-stefanko-ch`):
- Server: `nexus-stefanko-ch`
- Firewall: `nexus-stefanko-ch-fw`
- SSH Key: `nexus-stefanko-ch-key`
- Tunnel: `nexus-stefanko-ch`
- Access Apps: `nexus-stefanko-ch <ServiceName>`
- D1 Database: `nexus-stefanko-ch-db`
- Worker: `nexus-stefanko-ch-worker`
- Pages Project: `nexus-stefanko-ch-control`

### Service Configuration
Services are defined in `config.tfvars`:
```hcl
services = {
  service-name = {
    enabled   = true
    subdomain = "app"      # → https://app.domain.com
    port      = 8080       # Must match docker-compose
    public    = false      # false = requires Cloudflare Access login
  }
}
```

### Docker Network
Every container that talks to another stack, in either direction, joins the
external `app-network`. So does the one the tunnel routes to. That includes a
worker whose jobs connect to other stacks, such as `airflow-scheduler` or
`prefect-worker`:
```yaml
networks:
  app-network:
    external: true
```

Two kinds of container stay off it, on a network of the stack's own:

- **Those that only their own stack uses**: its database, cache, queue or setup
  container, and a worker that connects to nothing outside. Nothing else should
  reach them, and the backup goes through `docker exec`, not the network. The shared `postgres` stack is
  the deliberate exception.
- **Those that must not reach other stacks**: `forgejo-dind` runs untrusted
  workflow code, so it joins only `forgejo-ci`
  (`test_forgejo_dind_stays_off_app_network`).

### Code Examples (`examples/workspace-seeds/`)

Sample code that ships with Nexus-Stack and gets auto-seeded into every user's Forgejo workspace repo on spin-up. **The `_phase_seed` orchestrator phase (in `src/nexus_deploy/orchestrator.py`, delegating to `src/nexus_deploy/seeder.py`) walks `examples/workspace-seeds/` recursively and POSTs each file under the `nexus_seeds/` prefix in the workspace repo via Forgejo's contents API**, so `workspace-seeds/kestra/flows/x.yaml` lands at the user repo's `nexus_seeds/kestra/flows/x.yaml`, registered by `system.flow-sync` under namespace `nexus-tutorials`. The `nexus_seeds/` prefix (introduced in #501) keeps Nexus-Stack-managed files visually separated from the user's own course material at the repo root.

When adding or editing seeded examples:

1. **Stay inside `examples/workspace-seeds/`.** Reference material that is *not* meant to land in the workspace repo goes in a sibling directory (e.g. `examples/contributing/`), explicitly labelled "not auto-seeded" in `examples/README.md`.
2. **Two folder conventions, pick the right one:**
   - **Per-stack folder** (e.g. `kestra/flows/`, `kestra/workflows/`) — when the seed is unambiguously tied to one Nexus-Stack and that stack expects to find it at a stack-specific path. Today only `kestra/` qualifies.
   - **Per-consumer-type folder** (e.g. `notebooks/`, `scripts/`, `dbt/`, `sql/`) — when the same files are consumed by *several* stacks (notebooks → Jupyter + Marimo + code-server; SQL → DuckDB + Trino + ClickHouse). New top-level subdirs need a corresponding consumer wired up.
3. **No schedule triggers in seeded Kestra flows.** Seeded flows live on every user stack — a cron trigger fires N times when there are N users, multiplying CloudFront downloads, R2 egress, Databricks Free-Edition quota burn, and Kestra container CPU. Examples are teaching artifacts; users hit **Execute** in the Kestra UI to run them. If you genuinely need a scheduled flow, register it directly via the orchestrator's `_phase_kestra_register` (defined in `src/nexus_deploy/orchestrator.py`, delegating to the `register_flow` helper in `src/nexus_deploy/kestra.py`; the `system.flow-sync` flow is the existing example) — that's infrastructure, not a learning sample, and lives outside `workspace-seeds/`.
4. **Reference Infisical-managed secrets only via `{{ secret('NAME') }}`.** Hardcoding credentials in `examples/` is a public-repo leak. During each spin-up, the orchestrator's `_phase_kestra_secret_sync` (in `src/nexus_deploy/orchestrator.py`, delegating to `src/nexus_deploy/secret_sync.py`) fetches every secret from every Infisical folder, base64-encodes the values, and writes them as `SECRET_<NAME>=<base64>` env-var entries into a delimited block in `stacks/kestra/.env` (look for `BEGIN nexus-secret-sync` in the rendered remote script). Kestra is then `--force-recreate`d so its `EnvVarSecretProvider` loads the new values at startup. `GITEA_TOKEN` is added by the same step as a special case (it's generated post-Gitea-start and isn't in Infisical at the time of the bootstrap push). Net result: seeded flows can reference any Infisical key by name via `{{ secret('NAME') }}` without further setup. Note: this is the OSS-compatible mechanism — the older "POST to /api/v1/secrets/<ns>/<key>" path doesn't exist in Kestra OSS (returns 404; the corresponding GET endpoint reports `readOnly: true`).
5. **Make seed files idempotent.** A user may execute a seeded flow more than once. Either detect pre-existing state and skip, or design the flow so re-runs are safe (overwriting outputs is fine; accumulating side-effects is not).
6. **Existing files in Forgejo are overwritten only if nobody edited them.** The seed loop `POST`s (create-only); on a 422 it updates the file only when its content is still an earlier shipped version, listed in `examples/workspace-seeds-history.json`, and otherwise counts it as `SKIPPED`. User edits persist across re-deploys. **After changing a seed file, regenerate that manifest** with `uv run python -m nexus_deploy.seeder` — `tests/unit/test_seeder.py` fails CI when it is stale. Renaming or moving a seed does not update anything: the workspace keeps the old file and gets the new one alongside.

7. **Keep a seeded marimo notebook's module docstring under ~450 bytes.**
   marimo decides a `.py` file is a notebook by reading only the **first 512
   bytes** and looking for both `import marimo` and `marimo.App`
   (`marimo/_server/files/directory_scanner.py`, `READ_LIMIT = 512`). A long
   module docstring pushes both past that window, and the file then appears
   in marimo's file browser with a plain code icon instead of a notebook
   icon.

   Nothing fails when this happens — the notebook opens and runs perfectly
   by direct URL. The only symptom is that users conclude the seeds are not
   there, which is exactly how it was reported, twice, before anyone looked
   at an icon. Five of six seeds were over the limit; the sixth passed at
   byte 419, by luck.

   So keep a short summary docstring — it is what a reader sees on GitHub —
   and put the rest in the notebook's **first `mo.md` cell**, where a reader
   of the notebook sees it instead. Do **not** reach for marimo's
   `# /// script` escape hatch, which makes it read the whole file: that
   block exists for PEP 723 metadata and changes `uv run` behaviour.

   `tests/unit/test_workspace_seeds.py` enforces the rule against the real
   tree, so a violation fails CI rather than shipping silently.

Full details — including the `kestra/flows/` vs `kestra/workflows/` distinction, Kestra namespace derivation from subdirs, and how to add a new per-stack or per-consumer subtype — live in [examples/README.md](examples/README.md).

## Commit Convention

We use [Conventional Commits](https://www.conventionalcommits.org/). All commit messages must follow this format:

```
<type>(<scope>): <description>
```

### Types

| Type | Description | Example |
|------|-------------|---------|
| `feat` | New feature | `feat(stacks): Add Apache Spark integration` |
| `fix` | Bug fix | `fix: Correct Grafana port mapping` |
| `refactor` | Code restructuring | `refactor: Simplify deploy script` |
| `docs` | Documentation | `docs: Update installation instructions` |
| `chore` | Maintenance | `chore: Update dependencies` |
| `ci` | CI/CD changes | `ci: Add release workflow` |

### Scopes (optional)

| Scope | Use for |
|-------|---------|
| `stacks` | Docker stack changes |
| `tofu` | OpenTofu/Infrastructure changes |
| `docs` | Documentation |
| `ci` | GitHub Actions / CI |
| `scripts` | Shell scripts |

### Breaking Changes

Add `!` after the type for breaking changes:
```bash
feat!: Change secret management to Vault-only
```

See [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md) for full details.

## Git Workflow

**Never commit directly to the `main` branch.** The `main` branch is protected and should only be modified via Pull Requests.

**Never merge Pull Requests.** Only create PRs and push commits — the user
merges, after whatever review they want.

**No reviewer is required, but one check can block.** The automated reviewers
that actually run here are CodeRabbit, Sourcery and CodeQL. The first two only
comment. CodeQL is different: the active `protect_main` ruleset carries a
`code_scanning` rule (`alerts_threshold: errors`,
`security_alerts_threshold: high_or_higher`), so unresolved CodeQL findings at
or above those thresholds hold a merge. Repository admins bypass it
(`bypass_actors: RepositoryRole/always`), which is why it has never been felt
here — a contributor without that role would feel it. Read the ruleset rather
than this paragraph when it matters:

```bash
gh api repos/stefanko-ch/Nexus-Stack/rulesets --jq '.[] | "\(.name) \(.enforcement)"'
```

Copilot was named here as a gate for a long time and never reviewed a PR —
#907, #908, #913 and #914 all merged or stand ready with no Copilot review —
so that rule described a step that never happened. It is **not** in the
ruleset either: its rules are `deletion`, `non_fast_forward`, `pull_request`
and `code_scanning`, with no `copilot_code_review` among them.

**Do NOT automatically create Pull Requests.** Wait for the user to explicitly request a PR before creating one. The user may want to make additional changes, test locally, or review the commits first.

**Parallel feature branches are allowed if they touch disjoint files.** Concurrent PRs are fine when each branch operates on a different code area (e.g. one PR on `stacks/metabase/`, another on `control-plane/src/components/`, a third on `src/nexus_deploy/orchestrator.py`). Before starting a new branch, verify the file scope doesn't overlap with any in-flight branch — if it does, finish the existing one (or close it) first, otherwise the second branch will hit a rebase + manual merge-conflict resolution on a file you've already touched.

**Practical guardrails when running parallel branches:**

- Before creating each new branch, `git fetch --prune origin` + check open PRs (`gh pr list --state open`). Confirm none of them touch the same files you're about to.
- Keep each branch single-purpose. Don't start adding new unrelated changes to a branch that's already in review — open a fresh branch instead.
- When one of the parallel PRs merges, the others may need a quick `git fetch && git rebase origin/main` if `main` moved over a file they share (rare with disjoint scopes; common with broad refactors).
- Don't run more than 3-4 PRs in flight at once — automated review threads accumulate cognitively, and you (the human) lose track of what's where. Sequential is still the right default for related work.

**Same-file changes still need sequencing.** If two issues both need an edit to the same file (e.g. both modify `compose_runner.py`), do them in one branch as separate commits, or do one branch first and rebase the second after the first merges. Parallel branches racing on the same file are the failure mode the old "one at a time" rule was guarding against — that part is still real.

### Commit and Push Workflow

**When making code changes, follow this workflow:**

1. **After making changes, immediately inform the user** what exactly was changed:
   - Describe the specific files modified
   - Explain what was added, removed, or changed
   - Mention any important details or considerations

2. **Commit the changes immediately** after informing the user:
   - Use conventional commit format: `type(scope): description`
   - Include a detailed commit message explaining what was done
   - Stage only the relevant files

3. **Run one local CodeRabbit round before pushing** (see below).

4. **Ask the user before pushing**:
   - After committing, ask: "Soll ich pushen?" or "Should I push?"
   - Wait for explicit confirmation before pushing to remote
   - Do NOT push automatically unless explicitly requested

**Example workflow:**
```
1. Make code changes
2. Run the affected tests / checks — see "Mandatory Testing" above
3. "I've added a new step to delete R2 bucket in destroy-all.yml workflow..."
4. git commit -m "fix(ci): Add R2 bucket cleanup..."
5. coderabbit review --agent --base main   # exactly once
6. Fix what is genuinely valid, re-run the tests, commit as a follow-up
7. "Soll ich pushen?" / "Should I push?"   # report dismissed findings here
8. Wait for user confirmation
9. git push (only if confirmed)
```

### Local CodeRabbit round before pushing — exactly one

Before asking to push a branch, run the CodeRabbit CLI once against
`main` and act on what it finds:

```bash
coderabbit review --agent --base main
```

**Exactly one round. Never re-run it to check your own fix.** The point
is to catch what would otherwise arrive as a PR comment twenty minutes
later, not to iterate to silence. A second run costs another review,
finds progressively more marginal things, and is the pedantic loop that
`.claude/skills/fix-pr-comments` already warns about at the PR stage.
If a finding is too big to fix in this round, file an issue and push.

**Say what this does not cover.** The round reviews the diff as it stands
when you run it, so the fixes you make in response are themselves never
locally reviewed. That gap is inherent to a single round and cannot be
closed by moving the round later: wherever it sits, whatever you change
after it is unreviewed. The gap is deliberate, and the PR review is what
covers it — so do not add a second local round to chase it, and do not
describe this step as a complete pre-push filter, because it is not one.

**Report the round, every time, unprompted.** The round is worthless if
nobody can tell whether it happened. Two places, in this order — the
second happens later, because a PR usually does not exist yet at the
first:

- **In the message that asks to push**, state the commit SHA that was
  reviewed, the number of findings, and a one-line verdict per finding.
  Zero findings is a result and gets reported too — "reviewed <sha>, 0
  findings" — not silence. This one is always possible and never skipped.
- **In the PR description, when the PR is created** — which is a separate
  step the user asks for, never automatic. Carry the same summary in, so
  the reviewer knows what a machine already looked at and what was
  dismissed. On a branch that never becomes a PR, this half simply does
  not apply; it is not a reason to delay the push report.

Never say a round ran without naming the SHA it ran against. A review of
an earlier commit is not a review of the branch, and that difference is
invisible unless the SHA is written down.

When the round could **not** run — CLI missing, not authenticated, quota
exhausted — say exactly that in both places instead: "local CodeRabbit
round skipped: <reason>". Never a SHA, never a finding count, never
anything that reads like a result. The point of reporting is to make the
absence visible, so a skipped round that is described vaguely is worse
than one described plainly.

Triage the findings exactly like PR review comments — the same bucket
framework, the same scepticism. A local finding is not more authoritative
for being local. Dismiss what misreads the code, and say why — never
silently. Where a dismissal accompanies a fix, the follow-up commit
message is the place for it. Where you dismiss everything there is no
follow-up commit, so it goes in the message that asks to push. Do not
amend the earlier commit or manufacture an empty one to hold a
sentence.

The review is not a test run. It reads the diff; it does not execute
anything. "Mandatory Testing" above still applies to the original commit
and to every follow-up.

What the flags mean, since the defaults are not what you want here:

- `--base main` compares the whole branch against `main`, which is what
  you want after committing — verified: a run on a branch whose only
  change was already committed reviewed that file. The bare `coderabbit
  review` reviews "tracked changes" per its own `--help`, and there are
  separate `--committed` / `--uncommitted` flags; if you drop `--base`,
  confirm the `reviewedFiles` list in the output is not empty rather
  than reading a silent pass as a clean branch.
- `--agent` emits structured JSON findings instead of prose.
- `--light` exists for a cheaper pass; use it only when a branch is
  large and obviously mechanical.

Requires the CLI (`brew install --cask coderabbit` — it is a cask, not
a formula) and `coderabbit auth login`. If it is not installed or not
authenticated, say so and push without it rather than silently skipping
the step — a skipped check that nobody knows was skipped is worse than
no check.

### PR Titles for Release Notes

**PR titles are used to generate release notes.** The release pipeline extracts PR titles (not individual commits) to create the changelog. Therefore:

- **PR titles must follow Conventional Commits format**: `type(scope): description`
- The PR title determines the changelog category (Features, Bug Fixes, etc.)
- Individual commits within a PR can be WIP or fix-ups - only the PR title matters

**Examples:**
```
feat(stacks): Add Excalidraw whiteboard stack     → Listed under "🚀 Features"
fix(ci): Use PR titles for release notes          → Listed under "🐛 Bug Fixes"
docs: Update setup guide for R2 state backend     → Listed under "📚 Documentation"
```

**Bad examples (avoid):**
```
Update files                    → No conventional commit prefix
WIP: still working on it        → Not descriptive
Merge branch 'main' into feat   → Merge commits should not be PR titles
```

### After merging, check that Release Please saw the commit

**Release Please drops commits it cannot parse, silently, with a green
workflow.** It logs one line and carries on:

```
❯ commit could not be parsed: 9e016e2 feat: Make a Nexus-Stack operable as …
✔ Considering: 5 commits
```

Six commits existed since `v0.74.0`. The feature never reached
`CHANGELOG.md`, and nothing failed — no red check, no warning on release
PR #764. It was caught only because someone read that PR before merging
it, which is not a control. The repair landed on
`release-please--branches--main` as `93254c3`, minutes before the merge
that cut `v0.75.0`.

So after merging a PR, confirm the commit arrived. Pin every input —
the run for *this* SHA, the tag reachable from *the remote* `main`:

```bash
# Everything hangs off a successful fetch: without one, `origin/main` is
# whatever was last seen and every number below describes the wrong
# snapshot. Written as one `if` so that a failure stops the check without
# an `exit` — this is meant to be pasted into a terminal, and `exit` in an
# interactive shell closes it.
if ! git fetch --prune --tags origin; then
  echo "fetch failed — do not trust what follows"
else
  SHA=$(git rev-parse origin/main)

  # `.[0]` is the newest run for that SHA; requiring it to be completed
  # means a rerun in progress reads as "not finished" rather than falling
  # back to the older completed one.
  RID=$(gh run list --workflow=release-please.yml --branch main --commit "$SHA" \
          --json databaseId,status \
          --jq '.[0] | select(.status == "completed") | .databaseId')

  if [ -z "$RID" ]; then
    echo "Release Please has not finished for $SHA yet — try again in a minute."
  else
    gh run view "$RID" --log | grep -E "could not be parsed|Considering:"
    git log --oneline "$(git describe --tags --abbrev=0 origin/main)"..origin/main | wc -l
  fi
fi
```

None of that pinning is decoration. `--limit 1` returns the *previous*
run in the seconds before GitHub creates the new one, and a local `main`
or a local tag list that has not been fetched counts a different range
than Release Please processed. Either produces a comparison of two
unrelated numbers — a check that reports a mismatch that is not there, or
agreement that is not either. An empty `RID` means "not finished", not
"nothing to check", which is why it is a separate branch rather than an
empty grep.

Taking `.[0]` and *then* testing its status is the part that is easy to
get backwards. Filtering to completed runs first and taking the first
match returns the previous run while a rerun is in flight, so the check
reads a stale log and reports agreement about a run that has been
superseded. Written this way, an unfinished newest run yields nothing and
the guard fires. Exercised against all three shapes:

```text
[]                                                    -> ''  guard fires
[{id:2,in_progress},{id:1,completed}]                 -> ''  guard fires
[{id:9,completed}]                                    -> 9   proceeds
```

`gh --jq` also prints nothing for a `null` result, verified for a SHA with
no runs and for one whose runs the filter excludes — so no `// empty` is
needed here. A bare `jq` in a pipe *does* print `null`; if this call is
ever rewritten that way, the guard needs it back.

`Considering: N` must equal that commit count. If it does not, the
changelog is already wrong and the fix has to land **before** the release
PR is merged — the missing entry is added by hand to `CHANGELOG.md` on
`release-please--branches--main` *and* to the release PR body, since the
GitHub release notes come from the PR rather than from the branch. Any
further commit to `main` regenerates that branch and discards the repair.

What is *not* the cause, so nobody re-derives it: the subject was a valid
`feat:`, the message was not the longest in the batch, it contained no
carriage returns, and `conventional-commits-parser` parses it correctly on
its own (returns `type='feat'`). The rejection happens inside Release
Please's own wrapper and the trigger has not been isolated. The suspect is
a squash-merge body carrying a fenced code block whose lines look like git
trailers (`unset:`, `LABEL + accent:`) alongside a generated `Tests:`
section — suspect, not finding. This is why the check is on the *count*
rather than on a content rule: a rule guessed from an unproven cause would
be worse than useless.

### Development Workflow

1. Create a feature branch from `main`:
   ```bash
   git checkout main
   git pull origin main
   git checkout -b feat/my-feature
   ```

2. Make changes and commit with conventional commits:
   ```bash
   git add .
   git commit -m "feat: Add new feature"
   ```

3. Push and create a Pull Request:
   ```bash
   git push origin feat/my-feature
   ```

4. After PR review and merge → Release is created automatically

### Branch Cleanup Rules

**When cleaning up branches, NEVER delete:**
- `main` - Protected main branch
- `release-please--branches--main` - Used by Release Please to create release PRs

The `release-please--branches--main` branch is automatically managed by the Release Please GitHub Action. Deleting it will break the automated release process until a new commit triggers Release Please to recreate it.

**Safe to delete after merge:**
- Feature branches (`feat/*`)
- Fix branches (`fix/*`)
- Documentation branches (`docs/*`)
- Any other temporary development branches

**Sweep for stale merged branches whenever creating a new branch.** Before running `git checkout -b`, check for branches whose PR has already been merged and delete them (local + remote). Prevents the `git branch -a` listing from filling up with zombie branches that were merged days or weeks ago and never cleaned up.

```bash
# At the top of any new-branch workflow, before `git checkout -b`:
git fetch --prune origin
gh pr list --state merged --limit 20 --json number,headRefName,mergedAt
# For every local or remote branch that matches a merged PR's headRefName
# (excluding `main` and `release-please--branches--main`):
git push origin --delete <branch>   # remote
git branch -D <branch>              # local, if present
```

Don't sweep silently — report which branches were deleted in one line so the user sees what happened.

### Responding to PR Review Comments

**Critically evaluate every automated review comment before acting on it.**
CodeRabbit, Sourcery and CodeQL findings are machine-generated and may be
wrong, unnecessary, or counterproductive. A reviewer's confidence is not
evidence, and neither is its severity label. Do NOT blindly apply every
suggestion. For each comment:
- Does the suggestion actually improve the code, or is it cosmetic/pedantic?
- Could the suggestion introduce a new bug or break existing logic?
- Does it conflict with the project's patterns or architecture?
- Is the concern valid in this specific context, or is it generic advice?

Before applying any suggestion that re-adds previously removed code, check `git log -S "<removed code>"` to understand why it was removed. If it was intentionally removed, reject the suggestion and explain why.

Only fix comments that identify genuine issues. Dismiss or explain comments that are incorrect or not applicable.

**When addressing PR review comments, respond directly to each individual comment, not with a summary comment.**

- Use `gh api` to reply to each review comment thread
- Each fix should be addressed with a direct reply to the specific comment
- This creates clear traceability between comments and fixes
- Only use summary comments if explicitly requested by the reviewer

**How to reply directly to a PR review comment:**

```bash
# 1. Get the comment ID from the PR review comments
gh api repos/OWNER/REPO/pulls/PR_NUMBER/comments

# 2. Reply to a specific comment using in_reply_to
gh api repos/OWNER/REPO/pulls/PR_NUMBER/comments \
  -X POST \
  -f body="Fixed in commit abc1234 - description of fix" \
  -F in_reply_to=COMMENT_ID
```

**Example:**
```bash
# Reply to comment ID 2695714963 on PR #97
gh api repos/stefanko-ch/Nexus-Stack/pulls/97/comments \
  -X POST \
  -f body="Fixed in commit 53fa498 - removed redundant text." \
  -F in_reply_to=2695714963
```

**Workflow:**
1. Get all PR review comments: `gh api repos/OWNER/REPO/pulls/PR/comments`
2. Fix each issue in code
3. Commit fixes with descriptive message
4. Reply directly to each comment thread with the commit reference
5. Push changes

### Branch Naming

Use prefixes that match commit types:
- `feat/` - New features
- `fix/` - Bug fixes
- `docs/` - Documentation updates
- `refactor/` - Code refactoring
- `chore/` - Maintenance tasks

## Important Notes

- This is a **public open-source project** - code should be clean, well-documented, and secure
- **Never commit directly to `main`** - always use feature branches and PRs
- Target platform is **macOS** for local development
- Server runs **Ubuntu 26.04 LTS**
- Always test changes before committing
- Keep README.md updated when adding features
- Follow best security practices to protect sensitive data
- Follow Conventional Commits for all commit messages
- Always adapt documentation to reflect any changes made

## Documentation Drift Prevention

**Every PR must be checked for documentation impact.** Before creating or finalizing a PR, verify:

1. **Does this change affect any documentation?** Check:
   - `docs/stacks/*.md` - if a service was added, changed, or removed
   - `docs/admin-guides/setup-guide.md` - if setup steps, secrets, or workflows changed
   - `docs/admin-guides/updating.md` - if the update procedure or `update-from-upstream.yml` changed
   - `docs/admin-guides/optional-configuration.md` - if an optional setting (auto-shutdown policy, Resend, Docker Hub) changed
   - `docs/user-guides/control-plane.md` - if the Control Plane UI or API changed
   - `docs/admin-guides/debugging.md` / `docs/admin-guides/troubleshooting.md` - if debugging steps changed
   - `docs/admin-guides/docs-website-sync.md` - if the sync mechanism changed
   - `README.md` - if architecture, stack count, or overview changed
   - `services.yaml` - if service metadata changed (port, subdomain, image, description)
   - `CLAUDE.md` - if development guidelines or project structure changed

2. **Update affected docs in the same PR.** Never leave docs out of sync - the website at nexus-stack.ch pulls directly from `docs/` and `services.yaml`, so stale docs = stale website.

3. **Keep the reviewer instructions in sync with larger changes.** Two files
   describe project-specific conventions, security rules, and "do not flag
   this" trade-offs to the automated reviewers: `.coderabbit.yaml`
   (`path_instructions`, which demonstrably drives CodeRabbit's comments) and
   `.github/copilot-instructions.md`. If a change would invalidate a statement
   in either — new naming convention, new stack-addition step, new security
   rule, an issue getting closed that's referenced there, a convention
   flipping (e.g. the tutorial-link format change tracked in #456 eventually
   landing) — update it in the same PR. Stale instructions turn a reviewer
   into a noise generator, and `.coderabbit.yaml` already carries an audit
   note about four of its own instructions having asserted rules the repo
   does not follow.

   `.github/copilot-instructions.md` is kept because CodeRabbit reads that
   filename as an instruction source on some configurations — unverified
   here, and nothing in `.coderabbit.yaml` points at it. Since GitHub's
   Copilot reviewer does not run on this repository, treat the file as
   possibly dead weight rather than as a second source of truth: when the two
   disagree, `.coderabbit.yaml` is the one with observable effect.

4. **Stack count:** If stacks were added or removed, update the count in the `README.md` heading `## Stacks (N)` and add or remove the badge. `tests/unit/test_readme.py` fails when the heading, the badges and `stacks/` disagree.

## Documentation Image Syntax

**Never use HTML `<img>` tags in `docs/**/*.md`. Always use markdown `![alt](./assets/foo.png)` syntax.**

Why this matters — there is a concrete failure mode, not a style preference:

- Nexus-Stack documentation is synced to [nexus-stack.ch](https://nexus-stack.ch) by `scripts/fetch-docs.mjs` in the `stefanko-ch/nexus-stack.ch` repo. The website is built with Astro + Starlight.
- Astro only resolves, optimizes, and copies images referenced via markdown `![]()` syntax (it runs them through its content-collection image pipeline → `/_astro/*.webp`).
- HTML `<img src="./assets/foo.png">` tags are passed through unchanged. The `./assets/` relative path then resolves in the browser against the rendered page URL (e.g. `/docs/guides/user-guides/dashboard/assets/foo.png`) — a path that does not exist in the built site.
- Result: pages with HTML `<img>` tags either break the build (if the referenced image also isn't findable by Astro's content pipeline) or render with broken image icons at runtime. This happened in [PR #450](https://github.com/stefanko-ch/Nexus-Stack/pull/450).

**Rules:**

1. **Markdown-only for all `./assets/…` images.** Use `![Descriptive alt text](./assets/filename.png)`. Do not use `<img src="./assets/...">`.
2. **Descriptive alt text, not just the filename.** For accessibility and for the fallback when the image fails to load. `![Scheduled teardown toggle](./assets/settings-scheduled-teardown.png)` — not `![settings-scheduled-teardown](…)`.
3. **Do not use `style="width: N%"` or similar inline styles.** Starlight applies responsive image styling automatically. If you genuinely need a narrow image (icon, button), keep the source image itself small — do not rely on CSS width constraints.
4. **Assets go in the guide's own `assets/` folder** (e.g. `docs/user-guides/assets/`, `docs/admin-guides/assets/`). The website's `fetch-docs.mjs` syncs these into the matching subfolder next to the markdown so relative `./assets/…` paths resolve at build time.

## Documentation Internal Links

**For relative links between markdown files in `docs/**/*.md`, always include the `.md` extension.** Use `[Monitoring](./monitoring.md)`, not `[Monitoring](./monitoring)`.

Why this matters — same editor-vs-site mismatch as the image-syntax rule, different symptom:

- Starlight renders each `.md` file as a directory with a trailing slash: `docs/user-guides/control-plane.md` → `/docs/guides/user-guides/control-plane/`.
- A browser-side relative link `./monitoring` from that URL resolves to `/docs/guides/user-guides/control-plane/monitoring` — a child path that **does not exist**. The actual sibling page is at `/docs/guides/user-guides/monitoring/`.
- Result: every extension-less `./foo` link between guides returns 404 on the website, while looking fine in the GitHub viewer (which resolves file-relative, not URL-relative). This is a silent drift — the broken links only show up when a user actually clicks through on the live site. Happened in [PR #454](https://github.com/stefanko-ch/Nexus-Stack/pull/454).

**Rule:** Write `[text](./sibling.md)`. GitHub's markdown viewer follows that link as written. The website does not: Starlight leaves a relative `.md` link untouched, and it took a plugin in the website repository to make these links work there — `src/remark-doc-links.mjs` in `stefanko-ch/nexus-stack.ch`, which resolves each link in this repository's layout and rewrites it to the page's route.

This section used to say that Starlight strips the `.md` by itself. It never did. Every relative `.md` link in `docs/` was a 404 on the website, unnoticed until the stack catalogue started using them for all 163 stack names. Two consequences for writing docs:

- A link to a file the website does not sync — `docs/stacks/README.md`, `docs/CONTRIBUTING.md`, anything under `docs/proposals/`, source code — is rewritten to the file on GitHub. It works, but it takes the reader off the site, so prefer a synced page when one says the same thing.
- A site-absolute link such as `/docs/guides/admin-guides/` is passed through as written and is not checked by anything. Use a relative `.md` link instead.

This applies to **every** relative markdown-to-markdown link in `docs/`, not just user-guides.

## Closing Issues via PRs

**When creating a Pull Request, always check if there is a corresponding Issue that should be closed by the PR.**

Before creating a PR:
1. Search for related issues using `gh issue list` or by checking the repository issues
2. Look for issues that match the PR's purpose (feature requests, bug reports, etc.)
3. If a matching issue is found, include the closing keyword in the PR description

Use keywords in PR descriptions to automatically close issues when merged:

```markdown
Closes #7
Closes #4
Fixes #3
```

This creates a clear link between PRs and the issues they resolve and helps maintain project organization.

## Creating GitHub Issues and Pull Requests

**Problem:** Heredoc syntax (`<< 'EOF'`) in terminal commands causes parsing issues and garbled output.

**Solution:** Use the `create_file` tool to write the body file, then run `gh` command separately:

```bash
# Step 1: Use create_file tool to write body
create_file("/tmp/pr-body.md", "## Summary\n\nDescription here...")

# Step 2: Run gh command in terminal
gh pr create --title "feat: Title here" --body-file /tmp/pr-body.md

# Step 3: Clean up
rm /tmp/pr-body.md
```

**NEVER use heredoc in terminal:**
```bash
# BAD - causes garbled output in this environment
cat > /tmp/body.md << 'EOF'
content
EOF

# GOOD - use create_file tool instead
# (Assume /tmp/body.md was created with the create_file tool)
gh pr create --title "feat: Title here" --body-file /tmp/body.md
rm /tmp/body.md
```

**Important:**
- Always use `create_file` tool for multiline content (PR body, issue body)
- Use `/tmp/` directory for temp files (not in repo)
- Always clean up temp files after with `rm`
- The `--body-file` flag works reliably with files created by `create_file`
