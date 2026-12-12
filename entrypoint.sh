#!/bin/sh
# Railway hunter entrypoint.
# Secrets arrive via env vars (OCI_* / DISCORD_WEBHOOK_URL) — never baked into the image.
# oracle_vps.py materializes ~/.oci/config + API key from those env vars on startup.
set -eu

if [ -n "${OCI_SSH_PUBLIC_KEY:-}" ]; then
  mkdir -p "$HOME/.ssh"
  printf "%s\n" "$OCI_SSH_PUBLIC_KEY" > "$HOME/.ssh/id_ed25519.pub"
fi

exec python oracle_vps.py \
  --ssh-key "${HOME}/.ssh/id_ed25519.pub" \
  --interval "${HUNTER_INTERVAL:-60}" \
  --ocpus "${HUNTER_OCPUS:-1}" \
  --memory "${HUNTER_MEMORY:-6}"
