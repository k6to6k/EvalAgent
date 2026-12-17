#!/usr/bin/env bash
# Serve the preview against its configured, migrated PostgreSQL database.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
exec python "$ROOT/scripts/preview_serve.py"
