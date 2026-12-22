#!/bin/bash
# =============================================================================
# Run every proven stack's lifecycle probe on the server (release gate, #712)
# =============================================================================
# Env: PROBE_ACTION (create|verify), PROBE_TOKEN (letters, digits, - and _).
# Reads the proven set from services.yaml, runs
#   stacks/<name>/lifecycle-probe.sh <action> <token>
# on `nexus` over ssh for each, and fails if any probe fails or is missing.
# A probe is safe to repeat (create overwrites, verify only reads), so a
# dropped connection (ssh exit 255) is retried after each of the pauses in
# RETRY_PAUSES_S, 165 s in all: the tunnel has been seen dropping sessions for
# two and a half minutes after a deploy (#1051). Any other exit status is the
# probe's own answer and fails at once.
#
# A dropped session does not have to end the script on the server, so each
# probe runs under a lock of its own there. A retry waits for the attempt
# before it instead of writing the same artefact at the same time.
#
# Each probe gets PROBE_TIMEOUT_S (default 600 s, enough for the Spark
# round trips). A probe that hangs past it fails with exit 124 instead of
# holding the gate's lock and keeping its final teardown from starting.
# =============================================================================

set -uo pipefail

case "${PROBE_ACTION:-}" in
  create|verify) ;;
  *) echo "❌ PROBE_ACTION must be create or verify"; exit 2 ;;
esac
if ! [[ "${PROBE_TOKEN:-}" =~ ^[A-Za-z0-9_-]+$ ]]; then
  echo "❌ PROBE_TOKEN must be letters, digits, - and _"
  exit 2
fi

if ! PROVEN=$(python3 -c '
import yaml
services = yaml.safe_load(open("services.yaml"))["services"]
print("\n".join(sorted(n for n, e in services.items() if e.get("tier") == "proven")))
'); then
  echo "❌ Could not read the proven set from services.yaml"
  exit 1
fi
if [ -z "$PROVEN" ]; then
  echo "❌ services.yaml names no proven stack; the gate would check nothing"
  exit 1
fi

RETRY_PAUSES_S=(15 30 60 60)

FAILED=0
PASSED=0
while IFS= read -r stack; do
  probe="stacks/$stack/lifecycle-probe.sh"
  if [ ! -f "$probe" ]; then
    echo "❌ $stack: no $probe"
    FAILED=$((FAILED + 1))
    continue
  fi
  echo "── $stack: $PROBE_ACTION"
  retries=0
  while :; do
    timeout "${PROBE_TIMEOUT_S:-600}" ssh -o BatchMode=yes nexus flock "/run/lock/nexus-probe-$stack" bash -s -- "$PROBE_ACTION" "$PROBE_TOKEN" < "$probe"
    status=$?
    if [ "$status" -eq 124 ]; then
      echo "   no answer within ${PROBE_TIMEOUT_S:-600}s"
    fi
    if [ "$status" -ne 255 ] || [ "$retries" -ge "${#RETRY_PAUSES_S[@]}" ]; then
      break
    fi
    pause=${RETRY_PAUSES_S[$retries]}
    retries=$((retries + 1))
    echo "   ssh dropped (exit 255); retry $retries of ${#RETRY_PAUSES_S[@]} in ${pause}s"
    sleep "$pause"
  done
  if [ "$status" -eq 0 ]; then
    if [ "$retries" -gt 0 ]; then
      echo "   $stack answered on attempt $((retries + 1))"
    fi
    PASSED=$((PASSED + 1))
  else
    echo "❌ $stack: $PROBE_ACTION failed (exit $status)"
    FAILED=$((FAILED + 1))
  fi
done <<< "$PROVEN"

echo ""
if [ "$FAILED" -ne 0 ]; then
  echo "❌ Lifecycle probe ($PROBE_ACTION): $PASSED passed, $FAILED failed"
  exit 1
fi
echo "✅ Lifecycle probe ($PROBE_ACTION): all $PASSED proven stacks passed"
