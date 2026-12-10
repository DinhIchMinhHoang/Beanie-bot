#!/usr/bin/env bash
# One-time server setup, run by the owner as user `claude` (docker group, no sudo):
#   bash server_setup.sh            (from any dir; creates ~/beanie)
# Idempotent. Never touches .env contents.
set -euo pipefail

DIR="${BEANIE_DIR:-$HOME/beanie}"
CHOWN_IMG="python:3.12-slim-bookworm"   # already on the server; avoids pulling alpine

docker compose version >/dev/null || { echo "docker compose missing" >&2; exit 1; }

mkdir -p "$DIR/data" "$DIR/garage/meta" "$DIR/garage/data" "$DIR/docker/garage" "$DIR/scripts"

# No sudo: chown through a throwaway root container. Bot and Garage both run as uid 10001 (docker-compose.yml).
docker run --rm --user 0 --entrypoint chown -v "$DIR:/w" "$CHOWN_IMG" -R 10001:10001 /w/data /w/garage

# Copy compose files if this script was run from a repo checkout.
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." 2>/dev/null && pwd || true)"
if [[ -n "$SRC" && -f "$SRC/docker-compose.yml" && "$SRC" != "$DIR" ]]; then
  cp "$SRC/docker-compose.yml" "$DIR/"
  cp "$SRC/docker/garage/garage.toml" "$SRC/docker/garage/init.sh" "$DIR/docker/garage/"
  cp "$SRC/scripts/deploy.sh" "$DIR/scripts/"
fi

[[ -f "$DIR/.env" ]] && chmod 600 "$DIR/.env"

cat <<EOF

Server dir ready: $DIR

NEXT STEPS (owner):
1. Create $DIR/.env from .env.example (token, GARAGE_RPC_SECRET, GARAGE_ADMIN_TOKEN: openssl rand -hex 32).
   Then: chmod 600 $DIR/.env
2. Start Garage and bootstrap S3 once:
     cd $DIR && docker compose up -d garage && bash docker/garage/init.sh
   Copy Key ID / Secret key into .env (S3_ACCESS_KEY, S3_SECRET_KEY).
3. Deploy SSH key. On YOUR machine:
     ssh-keygen -t ed25519 -f deploy_key -C github-deploy -N ""
   Append deploy_key.pub to ~claude/.ssh/authorized_keys on this server (chmod 600 that file).
   Put the private deploy_key in GitHub secret DEPLOY_SSH_KEY, then delete it locally.
   Host key line for DEPLOY_KNOWN_HOSTS, from a trusted machine on the tailnet:
     ssh-keyscan -t ed25519 100.109.221.32
4. Tailscale ACL (admin console -> Access controls), merge:
   "tagOwners": { "tag:ci": ["autogroup:admin"] },
   "grants": [ { "src": ["tag:ci"], "dst": ["100.109.221.32"], "ip": ["tcp:22"] } ]
   (docs/CICD.md has the full snippet.)
5. First deploy: push to main, or run workflow "CI-CD" manually (workflow_dispatch).
EOF
