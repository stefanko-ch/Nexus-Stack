#!/usr/bin/env bash
# =============================================================================
# template-version.sh - print the Nexus-Stack release this checkout sits at
# =============================================================================
# Two sources, in this order:
#   .template-version              written by Nexus-Conductor into its forks
#   .release-please-manifest.json  in every tree; its value is the last release
#
# The second one covers a stack nobody manages from outside (#891). There
# /api/version could only ask the GitHub API, which a copy of this repository
# answers with 404 or 403, so the Control Plane header showed no version.
#
# Prints nothing when neither file holds a version. No jq: the lifecycle jobs
# also run on an image without it.
#
# Usage: template-version.sh   (from the repository root)
# =============================================================================
set -euo pipefail

VERSION=""
if [ -f .template-version ]; then
  VERSION=$(tr -d '[:space:]' < .template-version)
fi
if [ -z "$VERSION" ] && [ -f .release-please-manifest.json ]; then
  NUMBER=$(tr -d '[:space:]' < .release-please-manifest.json \
    | sed -nE 's/.*"\.":"([0-9]+\.[0-9]+\.[0-9]+[^"]*)".*/\1/p')
  if [ -n "$NUMBER" ]; then
    VERSION="v$NUMBER"
  fi
fi
printf '%s' "$VERSION"
