#!/bin/bash
# =============================================================================
# Sync Services to D1
# =============================================================================
# After a successful spin-up:
# 1. Insert new services from services.yaml to D1 (if not exist)
#    - Core services (core: true) are enabled by default
#    - All other services are disabled by default
# 2. Update existing services metadata (subdomain, port, description, core, public)
#    while preserving the enabled state from D1 (user's Control Plane choice)
# 2.5 When the run was dispatched with a service list, set enabled to that
#    list plus the core services: that is what the run deployed
# 3. Set deployed = enabled for all services (mark as deployed)
#
# Environment variables required:
#   CLOUDFLARE_API_TOKEN  - Cloudflare API token with D1 access
#   CLOUDFLARE_ACCOUNT_ID - Cloudflare account ID
#   DOMAIN                - Domain for database name derivation
# Optional:
#   ENABLED_SERVICES_INPUT - the workflow's `enabled_services` input
#   KEEP_SERVICE_SELECTION - "true": leave `enabled` and `deployed` alone
# =============================================================================

set -euo pipefail

# Cleanup trap for temporary files.
# shellcheck disable=SC2329  # invoked by the `trap` on the next line, which shellcheck does not follow
cleanup_temp_files() {
  rm -f /tmp/init_services.sql /tmp/update_services.sql /tmp/d1_verify.json /tmp/d1_verify.err
}
trap cleanup_temp_files EXIT INT TERM

# Function to safely sanitize error output (remove secrets/tokens)
sanitize_error() {
  local error="$1"
  # Remove potential secrets/tokens (API tokens, access keys, etc.)
  echo "$error" | sed \
    -e 's/\([Aa][Pp][Ii][_-][Tt][Oo][Kk][Ee][Nn]\)[^[:space:]]*/API_TOKEN_HIDDEN/g' \
    -e 's/\([Aa][Cc][Cc][Ee][Ss][Ss][_-][Kk][Ee][Yy]\)[^[:space:]]*/ACCESS_KEY_HIDDEN/g' \
    -e 's/\([Ss][Ee][Cc][Rr][Ee][Tt][_-][Kk][Ee][Yy]\)[^[:space:]]*/SECRET_KEY_HIDDEN/g' \
    -e 's/\([Bb][Ee][Aa][Rr][Ee][Rr]\)[^[:space:]]*/BEARER_TOKEN_HIDDEN/g' \
    -e 's/\([Aa][Uu][Tt][Hh][Oo][Rr][Ii][Zz][Aa][Tt][Ii][Oo][Nn]\)[^[:space:]]*/AUTH_TOKEN_HIDDEN/g' \
    -e 's/\([Tt][Oo][Kk][Ee][Nn]\)[^[:space:]]*/TOKEN_HIDDEN/g' \
    -e 's/\([Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd]\)[^[:space:]]*/PASSWORD_HIDDEN/g'
}

# Validate required environment variables
if [ -z "${CLOUDFLARE_API_TOKEN:-}" ] || [ -z "${CLOUDFLARE_ACCOUNT_ID:-}" ] || [ -z "${DOMAIN:-}" ]; then
  echo "⚠️ Missing required env vars for D1 sync - skipping"
  exit 0
fi

# Derive D1 database name from domain
D1_DATABASE_NAME="nexus-${DOMAIN//./-}-db"

echo "📊 Syncing services to D1..."
echo "  D1 Database: $D1_DATABASE_NAME"
echo "  Domain: $DOMAIN"
echo "  Working directory: $(pwd)"
echo "  services.yaml exists: $([ -f services.yaml ] && echo 'yes' || echo 'no')"

# Step 0: Migrate D1 schema - add new columns if they don't exist
echo "🔄 Running D1 schema migrations..."
# Execute each ALTER TABLE separately (SQLite doesn't support IF NOT EXISTS for columns)
for COL_SQL in \
  "ALTER TABLE services ADD COLUMN category TEXT DEFAULT ''" \
  "ALTER TABLE services ADD COLUMN website TEXT DEFAULT ''" \
  "ALTER TABLE services ADD COLUMN long_description TEXT DEFAULT ''" \
  "ALTER TABLE services ADD COLUMN landing_path TEXT DEFAULT ''" \
  "ALTER TABLE services ADD COLUMN api_only INTEGER DEFAULT 0" \
  "ALTER TABLE services ADD COLUMN tier TEXT DEFAULT 'best-effort'"; do
  # An existing column is the expected answer on every run after the
  # first. Anything else is a real failure: the INSERT/UPDATE batches
  # below name every one of these columns and would fail on a missing
  # one anyway, later and less clearly. Same handling as migrate_column
  # in setup-control-plane.yaml.
  MIGRATE_FAILED=0
  MIGRATE_ERROR=$(npx wrangler@4.129.0 d1 execute "$D1_DATABASE_NAME" --remote --command "$COL_SQL" 2>&1) || MIGRATE_FAILED=1
  if [ "$MIGRATE_FAILED" -ne 0 ]; then
    # `case` rather than `grep -q`: an early-exiting reader under
    # pipefail can fail the pipe on SIGPIPE (test_sigpipe_under_pipefail).
    case "$(printf '%s' "$MIGRATE_ERROR" | tr '[:upper:]' '[:lower:]')" in
      *"duplicate column"* | *"already exists"*) ;;
      *)
        echo "❌ D1 migration failed: $COL_SQL"
        echo "   wrangler output: ${MIGRATE_ERROR:-(no output)}"
        exit 1
        ;;
    esac
  fi
done
echo "  ✅ Schema migrations complete (new columns added or already exist)"

# Step 1: Initialize/Update services from services.yaml
if [ -f "services.yaml" ]; then
  echo "  Syncing services from services.yaml..."

  # Parse services.yaml using Python yaml library and generate INSERT/UPDATE statements
  python3 << 'PYEOF'
import yaml
import sys
import re

def validate_service_name(name):
    """Validate service name to prevent SQL injection.
    Only allows lowercase letters, numbers, hyphens, and underscores.
    """
    if not isinstance(name, str):
        return False
    if len(name) == 0 or len(name) > 63:  # Max length for service names
        return False
    # Only allow: lowercase letters, numbers, hyphens, underscores
    if not re.match(r'^[a-z0-9_-]+$', name):
        return False
    return True

def validate_services_yaml(data):
    """Validate services.yaml structure and required fields."""
    errors = []

    if not data:
        errors.append("services.yaml is empty")
        return errors

    if 'services' not in data:
        errors.append("Missing 'services' key in services.yaml")
        return errors

    services = data['services']
    if not isinstance(services, dict):
        errors.append("'services' must be a dictionary/map")
        return errors

    if len(services) == 0:
        errors.append("No services defined in services.yaml")
        return errors

    # Required fields for each service
    # Note: subdomain is not required for internal_only services
    required_fields = ['port', 'image']

    for name, config in services.items():
        # Validate service name format
        if not validate_service_name(name):
            errors.append(f"Invalid service name '{name}': must be 1-63 characters, lowercase letters, numbers, hyphens, underscores only")
            continue

        if not isinstance(config, dict):
            errors.append(f"Service '{name}': config must be a dictionary")
            continue

        # Check required fields
        for field in required_fields:
            if field not in config:
                errors.append(f"Service '{name}': missing required field '{field}'")

        # Check subdomain is present for non-internal services
        is_internal_only = config.get('internal_only', False)
        if not is_internal_only and 'subdomain' not in config:
            errors.append(f"Service '{name}': missing required field 'subdomain' (required for non-internal services)")

        # Validate field types and values
        if 'port' in config:
            port = config['port']
            if not isinstance(port, int) or port < 1 or port > 65535:
                errors.append(f"Service '{name}': port must be an integer between 1 and 65535, got {port}")

    return errors

try:
    with open('services.yaml', 'r') as f:
        data = yaml.safe_load(f)
except Exception as e:
    print(f"  ⚠️ Error reading services.yaml: {e}")
    sys.exit(1)

# Validate services.yaml structure
validation_errors = validate_services_yaml(data)
if validation_errors:
    print("  ⚠️ services.yaml validation failed:", file=sys.stderr)
    for error in validation_errors:
        print(f"    - {error}", file=sys.stderr)
    sys.exit(1)

if not data or 'services' not in data:
    print("  ⚠️ No services found in services.yaml")
    sys.exit(1)

services = data['services']
insert_statements = []
update_statements = []
service_names = []
invalid_services = []

for name, config in services.items():
    # Validate service name to prevent SQL injection
    if not validate_service_name(name):
        invalid_services.append(name)
        print(f"  ⚠️ Invalid service name '{name}' - skipping (only lowercase letters, numbers, hyphens, underscores allowed)", file=sys.stderr)
        continue

    service_names.append(name)

    subdomain = config.get('subdomain', '')
    port = config.get('port', 0)
    public = 1 if config.get('public', False) else 0
    core = 1 if config.get('core', False) else 0
    admin_only = 1 if config.get('admin_only', False) else 0
    api_only = 1 if config.get('api_only', False) else 0
    # One of three fixed strings, never the raw yaml value, so nothing from
    # the file reaches the SQL below unchecked (#712).
    if core:
        tier = 'core'
    elif config.get('tier') == 'proven':
        tier = 'proven'
    else:
        tier = 'best-effort'
    description = config.get('description', '')
    category = config.get('category', '')
    website = config.get('website', '')
    long_description = config.get('long_description', '')
    landing_path_raw = config.get('landing_path', '')

    # Coerce landing_path to string before calling string methods — operator
    # may have written `landing_path: null` (YAML's None) or a non-string in
    # services.yaml. Without this guard the .replace() call below crashes
    # the whole D1 sync.
    if not isinstance(landing_path_raw, str):
        if landing_path_raw is not None:
            print(f"  ⚠️ Service '{name}': landing_path must be a string (got {type(landing_path_raw).__name__} {landing_path_raw!r}), skipping field", file=sys.stderr)
        landing_path = ''
    else:
        landing_path = landing_path_raw

    # Escape single quotes in text fields for SQL
    description = description.replace("'", "''")
    category = category.replace("'", "''")
    website = website.replace("'", "''")
    long_description = long_description.replace("'", "''")
    landing_path = landing_path.replace("'", "''")

    # Validate landing_path: must start with '/' if non-empty, prevent injection-via-host
    if landing_path and not landing_path.startswith('/'):
        print(f"  ⚠️ Service '{name}': landing_path must start with '/' (got {landing_path!r}), skipping field", file=sys.stderr)
        landing_path = ''

    # Validate and escape subdomain (same rules as service name)
    if subdomain and not re.match(r'^[a-z0-9_-]+$', subdomain):
        print(f"  ⚠️ Invalid subdomain '{subdomain}' for service '{name}' - using service name as fallback", file=sys.stderr)
        subdomain = name

    # For new services: only core services are enabled by default
    # This is the key change: enabled = core (not from config file)
    enabled = core

    # INSERT OR IGNORE - only creates if not exists (preserves enabled state if already exists)
    # New services: core services enabled, others disabled
    insert_sql = f"INSERT OR IGNORE INTO services (name, enabled, deployed, subdomain, port, public, core, admin_only, description, category, website, long_description, landing_path, api_only, tier, updated_at) VALUES ('{name}', {enabled}, {enabled}, '{subdomain}', {port}, {public}, {core}, {admin_only}, '{description}', '{category}', '{website}', '{long_description}', '{landing_path}', {api_only}, '{tier}', datetime('now'));"
    insert_statements.append(insert_sql)

    # UPDATE - sync metadata for existing services (preserve enabled state from D1)
    # This ensures subdomain, port, description, core, public, category, website,
    # long_description, landing_path are always in sync with yaml
    update_sql = f"UPDATE services SET subdomain = '{subdomain}', port = {port}, public = {public}, core = {core}, admin_only = {admin_only}, description = '{description}', category = '{category}', website = '{website}', long_description = '{long_description}', landing_path = '{landing_path}', api_only = {api_only}, tier = '{tier}', updated_at = datetime('now') WHERE name = '{name}';"
    update_statements.append(update_sql)

# Write to temp files
with open('/tmp/init_services.sql', 'w') as f:
    f.write('\n'.join(insert_statements))
    if insert_statements:  # Ensure file ends with newline
        f.write('\n')

with open('/tmp/update_services.sql', 'w') as f:
    f.write('\n'.join(update_statements))
    if update_statements:  # Ensure file ends with newline
        f.write('\n')

if invalid_services:
    print(f"  ⚠️ Skipped {len(invalid_services)} invalid service(s): {', '.join(invalid_services)}", file=sys.stderr)

print(f"  Generated {len(insert_statements)} service insert statements")
print(f"  Generated {len(update_statements)} service update statements")
print(f"  Services found: {', '.join(sorted(service_names))}")
PYEOF

  # Execute the INSERT SQL (for new services) - BATCH execution to avoid rate limits
  if [ -f /tmp/init_services.sql ] && [ -s /tmp/init_services.sql ]; then
    INSERT_COUNT=$(wc -l < /tmp/init_services.sql | tr -d ' ')
    echo "  Executing $INSERT_COUNT INSERT statements in batch..."

    # Show which services will be inserted
    echo "  Services to insert:"
    while IFS= read -r sql; do
      # First match via sed's own `q`, not `| head -1`: under pipefail an
      # early-exiting reader can kill the writer with SIGPIPE (#883).
      SERVICE_NAME=$(sed -n "s/.*VALUES ('\([^']*\)'.*/\1/p;T;q" <<< "$sql")
      echo "    - $SERVICE_NAME"
    done < /tmp/init_services.sql

    # Execute ALL INSERTs in a single batch call (avoids rate limits)
    set +e
    WRANGLER_OUTPUT=$(npx wrangler@4.129.0 d1 execute "$D1_DATABASE_NAME" \
      --remote --file /tmp/init_services.sql 2>&1)
    WRANGLER_EXIT=$?
    set -e

    if [ $WRANGLER_EXIT -eq 0 ]; then
      echo "  ✅ Batch INSERT completed ($INSERT_COUNT services)"
    else
      SANITIZED_ERROR=$(sanitize_error "$WRANGLER_OUTPUT")
      echo "  ⚠️ Batch INSERT had issues (may be partial): $SANITIZED_ERROR" >&2
    fi
  else
    echo "  ℹ️  No new services to insert"
  fi

  # Execute the UPDATE SQL (for existing services - syncs metadata) - BATCH execution
  if [ -f /tmp/update_services.sql ] && [ -s /tmp/update_services.sql ]; then
    UPDATE_COUNT=$(wc -l < /tmp/update_services.sql | tr -d ' ')
    echo "  Executing $UPDATE_COUNT UPDATE statements in batch..."

    # Execute ALL UPDATEs in a single batch call (avoids rate limits)
    set +e
    WRANGLER_OUTPUT=$(npx wrangler@4.129.0 d1 execute "$D1_DATABASE_NAME" \
      --remote --file /tmp/update_services.sql 2>&1)
    WRANGLER_EXIT=$?
    set -e

    if [ $WRANGLER_EXIT -eq 0 ]; then
      echo "  ✅ Batch UPDATE completed ($UPDATE_COUNT services)"
    else
      SANITIZED_ERROR=$(sanitize_error "$WRANGLER_OUTPUT")
      echo "  ⚠️ Batch UPDATE had issues (may be partial): $SANITIZED_ERROR" >&2
    fi
  else
    echo "  ℹ️  No services to update"
  fi
else
  echo "  ⚠️ services.yaml not found - skipping sync"
fi

# Step 2: Sync firewall rules from services.yaml tcp_ports
echo "🔥 Syncing firewall rules from services.yaml..."
if [ -f "services.yaml" ]; then
  python3 << 'FWEOF'
import yaml
import sys
import re

def validate_service_name(name):
    if not isinstance(name, str):
        return False
    if len(name) == 0 or len(name) > 63:
        return False
    return bool(re.match(r'^[a-z0-9_-]+$', name))

try:
    with open('services.yaml', 'r') as f:
        data = yaml.safe_load(f)
except Exception as e:
    print(f"  Warning: Error reading services.yaml for firewall sync: {e}")
    sys.exit(0)

if not data or 'services' not in data:
    print("  No services found - skipping firewall sync")
    sys.exit(0)

services = data['services']
insert_statements = []
cleanup_statements = []

# DNS record mapping for known services
dns_records = {
    'redpanda': {'kafka': 'redpanda-kafka', 'schema-registry': 'redpanda-schema-registry', 'admin': 'redpanda-admin'},
    'redpanda-connect': {'api': 'redpanda-connect-api'},
    'postgres': {'postgres': 'postgres'},
}

for name, config in services.items():
    if not validate_service_name(name):
        continue
    safe_name = name.replace("'", "''")
    tcp_ports = config.get('tcp_ports', {})

    if not tcp_ports:
        # Service exists but has no tcp_ports — delete all its stale firewall rules
        cleanup_sql = f"DELETE FROM firewall_rules WHERE service_name = '{safe_name}';"
        cleanup_statements.append(cleanup_sql)
        continue

    valid_ports = []

    for label, port in tcp_ports.items():
        if not isinstance(port, int) or port < 1 or port > 65535:
            continue
        valid_ports.append(port)
        safe_label = label.replace("'", "''")
        dns_record = dns_records.get(name, {}).get(label, '')
        safe_dns_record = dns_record.replace("'", "''")
        insert_sql = f"INSERT OR IGNORE INTO firewall_rules (service_name, port, protocol, label, enabled, deployed, source_ips, dns_record, updated_at) VALUES ('{safe_name}', {port}, 'tcp', '{safe_label}', 0, 0, '', '{safe_dns_record}', datetime('now'));"
        insert_statements.append(insert_sql)
        if safe_dns_record:
            update_sql = f"UPDATE firewall_rules SET label = '{safe_label}', dns_record = '{safe_dns_record}', updated_at = datetime('now') WHERE service_name = '{safe_name}' AND port = {port};"
        else:
            update_sql = f"UPDATE firewall_rules SET label = '{safe_label}', updated_at = datetime('now') WHERE service_name = '{safe_name}' AND port = {port};"
        insert_statements.append(update_sql)

    # Delete stale firewall rules whose port is no longer in services.yaml tcp_ports
    if valid_ports:
        ports_list = ', '.join(str(p) for p in valid_ports)
        cleanup_sql = f"DELETE FROM firewall_rules WHERE service_name = '{safe_name}' AND port NOT IN ({ports_list});"
        cleanup_statements.append(cleanup_sql)

with open('/tmp/init_firewall_rules.sql', 'w') as f:
    f.write('\n'.join(insert_statements))
    if insert_statements:
        f.write('\n')
    # Append cleanup after inserts
    if cleanup_statements:
        f.write('\n'.join(cleanup_statements))
        f.write('\n')

print(f"  Generated {len(insert_statements)} firewall rule insert statements")
if cleanup_statements:
    print(f"  Generated {len(cleanup_statements)} stale port cleanup statements")
FWEOF

  if [ -f /tmp/init_firewall_rules.sql ] && [ -s /tmp/init_firewall_rules.sql ]; then
    FW_COUNT=$(wc -l < /tmp/init_firewall_rules.sql | tr -d ' ')
    echo "  Executing $FW_COUNT firewall rule statements (inserts + cleanups)..."

    set +e
    FW_OUTPUT=$(npx wrangler@4.129.0 d1 execute "$D1_DATABASE_NAME" \
      --remote --file /tmp/init_firewall_rules.sql 2>&1)
    FW_EXIT=$?
    set -e

    if [ $FW_EXIT -eq 0 ]; then
      echo "  ✅ Firewall rules synced ($FW_COUNT rules)"
    else
      SANITIZED_ERROR=$(sanitize_error "$FW_OUTPUT")
      echo "  ⚠️ Firewall rules sync had issues: $SANITIZED_ERROR" >&2
    fi
    rm -f /tmp/init_firewall_rules.sql
  else
    echo "  ℹ️  No firewall rules to insert"
  fi
else
  echo "  ⚠️ services.yaml not found - skipping firewall sync"
fi

# Step 2.5: Record a dispatched service list as `enabled`.
#
# A run dispatched with `enabled_services` (Nexus-Conductor's "Default
# services", initial-setup) deployed that list plus the core services and
# never read D1. Without this step Step 3 would copy D1's older `enabled`
# into `deployed`, and the Control Plane would show running stacks as off.
# It runs BEFORE Step 3 on purpose — unlike Step 4.5 — because these
# containers were started by this very run, so `deployed = 1` is true.
# An empty input means the run read D1 itself; nothing to record then.
# An input with no names in it (" , ") is a list, as the tfvars step
# treats it: that run deployed the core services only, and says so.
#
# The release gate deploys its own list on a stack that belongs to somebody,
# and tears it down again (#1049). Neither column may follow it.
if [ "${KEEP_SERVICE_SELECTION:-false}" = "true" ]; then
  echo "  ℹ️  Leaving the selected services in D1 as they are, as this run was told to"
else
  if [ -n "${ENABLED_SERVICES_INPUT:-}" ]; then
    echo "  Recording the dispatched service list as enabled..."
    if ! RECORD_SQL=$(ENABLED_SERVICES="$ENABLED_SERVICES_INPUT" python3 .github/scripts/record-enabled-services.py); then
      echo "  ❌ The dispatched service list could not be turned into SQL (see above)" >&2
      exit 1
    fi
    if [ -n "$RECORD_SQL" ]; then
      RECORD_FAILED=0
      RECORD_OUTPUT=$(npx wrangler@4.129.0 d1 execute "$D1_DATABASE_NAME" --remote --command "$RECORD_SQL" 2>&1) || RECORD_FAILED=1
      if [ "$RECORD_FAILED" -ne 0 ]; then
        SANITIZED_ERROR=$(sanitize_error "$RECORD_OUTPUT")
        echo "  ❌ Failed to record the dispatched service list in D1" >&2
        echo "     The stacks are deployed, but the Control Plane will show D1's older selection." >&2
        echo "  Error: ${SANITIZED_ERROR:-(no output)}" >&2
        exit 1
      fi
      # Only wrangler's exit status was read here, not the rows themselves.
      echo "  ✅ D1 accepted the update recording the dispatched list (plus core services) as enabled"
    fi
  fi

  # Step 3: Sync deployed state (set deployed = enabled for all)
  echo "  Syncing deployed state..."
  SQL="UPDATE services SET deployed = enabled, updated_at = datetime('now') WHERE deployed != enabled"

  DEPLOYED_OUTPUT=$(npx wrangler@4.129.0 d1 execute "$D1_DATABASE_NAME" --remote --command "$SQL" 2>&1)
  DEPLOYED_EXIT=$?

  if [ $DEPLOYED_EXIT -eq 0 ]; then
    echo "  ✅ Services deployed state synced"
  else
    SANITIZED_ERROR=$(sanitize_error "$DEPLOYED_OUTPUT")
    echo "  ⚠️ Failed to sync services deployed state (non-critical)" >&2
    echo "  Error: $SANITIZED_ERROR" >&2
  fi
fi

# Step 4: Sync firewall deployed state
echo "  Syncing firewall deployed state..."
FW_SQL="UPDATE firewall_rules SET deployed = enabled, updated_at = datetime('now') WHERE deployed != enabled"

FW_DEPLOYED_OUTPUT=$(npx wrangler@4.129.0 d1 execute "$D1_DATABASE_NAME" --remote --command "$FW_SQL" 2>&1)
FW_DEPLOYED_EXIT=$?

if [ $FW_DEPLOYED_EXIT -eq 0 ]; then
  echo "  ✅ Firewall deployed state synced"
else
  SANITIZED_ERROR=$(sanitize_error "$FW_DEPLOYED_OUTPUT")
  echo "  ⚠️ Failed to sync firewall deployed state (non-critical)" >&2
  echo "  Error: $SANITIZED_ERROR" >&2
fi

# Step 4.5: Enforce the `core = 1 → enabled = 1` invariant.
#
# The metadata UPDATE in Step 1 preserves the operator's `enabled` choice
# on purpose (so user-toggled non-core services aren't reset by a yaml
# sync). But that preservation also keeps an existing row at
# `enabled = 0` when its `core` flag flips from 0 → 1 across a deploy —
# i.e. when a service is promoted to a core service across deploys —
# leaving the row out of sync with the new invariant.
#
# This step MUST run AFTER Step 3 (services deployed = enabled). If it
# ran before, Step 3 would propagate the freshly-flipped `enabled = 1`
# into `deployed = 1` even though the actual container wasn't started
# in the just-finished spin-up (because deploy.sh saw the OLD enabled
# list when it ran). The Control Plane would then mis-report the
# newly-promoted core service as "deployed and running" when it's
# actually not.
#
# Two-phase rollout for the existing-install case:
#   1. This spin-up: enabled flips from 0 → 1 here, deployed stays 0.
#      Control Plane shows the service as "selected, pending deploy".
#   2. Next spin-up: deploy.sh sees enabled = 1, starts the container,
#      Step 3 propagates deployed = 1.
#
# Only the core services of THIS services.yaml, not every row with
# `core = 1`: Step 1 never touches a row services.yaml no longer has, so a
# retired core service keeps the flag in D1. Turning it on would undo
# Step 2.5, and the next spin-up reading D1 would fail on a name the tfvars
# generator does not know.
#
# Not after a release gate run either (#1049), which leaves the selection as
# it is; the next normal spin-up does this.
if [ "${KEEP_SERVICE_SELECTION:-false}" != "true" ]; then
  echo "  Enforcing core = 1 → enabled = 1 invariant..."
  set +e
  CORE_SQL=$(python3 .github/scripts/record-enabled-services.py --core-invariant)
  CORE_SQL_EXIT=$?
  set -e
  if [ $CORE_SQL_EXIT -ne 0 ]; then
    echo "  ⚠️ Could not read the core services from services.yaml; invariant not enforced" >&2
  elif [ -z "$CORE_SQL" ]; then
    echo "  ℹ️  services.yaml names no core services; nothing to enforce"
  else
    set +e
    WRANGLER_OUTPUT=$(npx wrangler@4.129.0 d1 execute "$D1_DATABASE_NAME" \
      --remote --command "$CORE_SQL" 2>&1)
    WRANGLER_EXIT=$?
    set -e
    if [ $WRANGLER_EXIT -eq 0 ]; then
      echo "  ✅ Core-services invariant enforced"
    else
      SANITIZED_ERROR=$(sanitize_error "$WRANGLER_OUTPUT")
      echo "  ⚠️ Core-services invariant UPDATE had issues: ${SANITIZED_ERROR:-(no output)}" >&2
    fi
  fi
fi

# Step 5: Final verification — every service in services.yaml is in D1.
#
# Status, output and diagnostics are kept apart on purpose. This step used to
# fold stderr into the JSON, read a path the document does not have, and turn
# the resulting jq failure into "✅ Found 0 services" (#943).
echo "  Verifying services in D1..."
set +e
npx wrangler@4.129.0 d1 execute "$D1_DATABASE_NAME" --remote --json \
  --command "SELECT name FROM services ORDER BY name" \
  > /tmp/d1_verify.json 2> /tmp/d1_verify.err
VERIFY_EXIT=$?
set -e

if [ $VERIFY_EXIT -ne 0 ]; then
  SANITIZED_ERROR=$(sanitize_error "$(cat /tmp/d1_verify.err 2>/dev/null)")
  echo "  ❌ Could not query D1, so the sync is NOT verified (wrangler exit $VERIFY_EXIT)" >&2
  echo "  Error: ${SANITIZED_ERROR:-(no output)}" >&2
  echo "❌ D1 sync could not be verified — the table may be incomplete" >&2
  exit 1
fi

set +e
python3 "$(dirname "$0")/verify-d1-services.py" /tmp/d1_verify.json services.yaml
VERIFY_STATUS=$?
set -e

case "$VERIFY_STATUS" in
  0)
    echo "✅ D1 sync complete"
    ;;
  1)
    # Confirmed: rows are missing. The Control Plane would show fewer stacks
    # than the release ships.
    echo "❌ D1 sync left services out — see the list above" >&2
    exit 1
    ;;
  *)
    # The answer could not be read. The inserts and updates above report a
    # failure as a warning and carry on, so this check is the only gate:
    # unreadable means the state is unknown, not that it is fine.
    echo "❌ D1 sync could not be verified — the table may be incomplete" >&2
    exit 1
    ;;
esac
exit 0
