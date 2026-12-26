#!/usr/bin/env bash
# Permanent daily entry point. No cron edits, full checkout or plaintext upload.
set -euo pipefail
exec bash "$(dirname "${BASH_SOURCE[0]}")/backup.sh" "$@"
