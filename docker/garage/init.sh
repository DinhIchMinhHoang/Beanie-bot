#!/usr/bin/env bash
# One-time Garage bootstrap. Run on the host from the compose dir, after `docker compose up -d garage`:
#   bash docker/garage/init.sh
# Idempotent: safe to re-run. Prints S3 key id/secret to stdout ONLY (copy into .env, never a file).
# Verified against Garage v1.0.1 (docs/DEPLOY.md, "Đo trên server thật").
set -euo pipefail

CAPACITY="${GARAGE_CAPACITY:-20GB}"   # CLI suffixes: B KB MB GB TB PB
BUCKET="${S3_BUCKET:-beanie}"
KEY_NAME="beanie-bot"
G() { docker compose exec -T garage /garage "$@"; }

# 1. Layout (single node, one zone). Skip if a layout is already applied.
NODE_ID="$(G node id -q | cut -d@ -f1)"   # prints <64-hex>@<rpc_public_addr>
if G status | grep -q "NO ROLE ASSIGNED"; then
  G layout assign -z dc1 -c "$CAPACITY" "$NODE_ID"
  G layout apply --version 1   # first layout is version 1; a repeat fails with "Invalid new layout version"
fi

# 2. Bucket (`bucket info` exits 1 when missing)
G bucket info "$BUCKET" >/dev/null 2>&1 || G bucket create "$BUCKET"

# 3. Key (secret only shown at creation)
if G key info "$KEY_NAME" >/dev/null 2>&1; then
  echo "Key $KEY_NAME already exists; secret not shown again (use 'garage key info --show-secret $KEY_NAME')." >&2
else
  G key create "$KEY_NAME"   # prints Key ID + Secret key to stdout
fi

# 4. Permissions (idempotent)
G bucket allow --read --write --owner "$BUCKET" --key "$KEY_NAME"
