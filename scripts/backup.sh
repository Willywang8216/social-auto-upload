#!/usr/bin/env bash
# See docs/ops-reliability.md for remote, key and separate config escrow.
set -euo pipefail
umask 077
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${SAU_RELEASE_PYTHON:-python3}" -B "$HERE/offsite_backup.py" backup "$@"
