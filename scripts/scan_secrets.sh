#!/bin/sh
# Fails if any commit holds a secret. Never prints the secret.
cd "$(dirname "$0")/.." || exit 1
exec docker run --rm -v "$PWD:/repo:ro" -e GIT_CONFIG_COUNT=1 -e GIT_CONFIG_KEY_0=safe.directory \
  -e GIT_CONFIG_VALUE_0='*' ghcr.io/gitleaks/gitleaks:v8.28.0 git /repo --redact --no-banner --verbose
