#!/usr/bin/env bash
# =============================================================================
# Print which example groups this stack's workspace gets (#932)
# =============================================================================
# Usage: read-seed-groups.sh <d1-database-name>
#
# Prints the `seed_groups` value the Control Plane's Settings page stores:
#   all              every folder of examples/workspace-seeds/ (also when the
#                    setting was never saved)
#   none             no examples
#   kestra,marimo    these folders
#
# Exits non-zero, printing nothing on stdout, when the setting cannot be
# read. The caller must not take that for `all`: seeding is create-only, so
# examples written against the owner's choice stay in the workspace, while
# a skipped seeding is made up for by the next spin-up that can read it.
# =============================================================================
set -euo pipefail

DB_NAME=${1:?usage: read-seed-groups.sh <d1-database-name>}
RETRY_DELAY=${SEED_GROUPS_RETRY_DELAY:-5}

for attempt in 1 2 3; do
  READ_FAILED=0
  OUTPUT=$(npx wrangler@4.129.0 d1 execute "$DB_NAME" --remote --json \
    --command "SELECT value FROM config WHERE key = 'seed_groups'" 2>/dev/null) || READ_FAILED=1
  # An empty result list is an answer (never saved). Anything that is not
  # the expected shape is not.
  if [ "$READ_FAILED" -eq 0 ] && VALUE=$(printf '%s' "$OUTPUT" | jq -er '
      .[0].results | if type != "array" then error("no results") else (.[0].value // "all") end' 2>/dev/null); then
    if ! [[ "$VALUE" =~ ^[a-z0-9_-]+(,[a-z0-9_-]+)*$ ]]; then
      echo "The stored seed_groups value is not a list of folder names" >&2
      exit 1
    fi
    printf '%s\n' "$VALUE"
    exit 0
  fi
  echo "Reading seed_groups from D1 failed (attempt $attempt of 3)" >&2
  [ "$attempt" -eq 3 ] || sleep "$RETRY_DELAY"
done
exit 1
