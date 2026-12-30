#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -n "${WORKSPACE_DIR:-}" ]; then
  TARGET_DIR="$WORKSPACE_DIR"
elif [ -d "/workspace/app" ]; then
  TARGET_DIR="/workspace"
elif [ -d "$SCRIPT_DIR/../environment/app" ]; then
  TARGET_DIR="$(cd "$SCRIPT_DIR/../environment" && pwd)"
else
  echo "ERROR: Target workspace 'app/' not found." >&2
  exit 1
fi

cp "$SCRIPT_DIR/patch_files/app/batch_ingest/service.py" "$TARGET_DIR/app/batch_ingest/service.py"
cp "$SCRIPT_DIR/patch_files/app/rollup_ledger/service.py" "$TARGET_DIR/app/rollup_ledger/service.py"
cp "$SCRIPT_DIR/patch_files/app/admission/service.py" "$TARGET_DIR/app/admission/service.py"
cp "$SCRIPT_DIR/patch_files/app/capacity_probe/service.py" "$TARGET_DIR/app/capacity_probe/service.py"

echo "Applied oracle Payment Clearing Capacity solution (M1-M4) to $TARGET_DIR/app"
