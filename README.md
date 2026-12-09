# oracle-vps

Automatically grab an **Oracle Cloud Always Free ARM VM** (`VM.Standard.A1.Flex`) despite the usual **“Out of host capacity”** wall.

Manual creation fails most of the time because free A1 capacity is scarce and frees up at random moments. This script keeps retrying the launch (default every ~60 seconds, rotating across your region’s availability domains) until one succeeds — then stops. It launches **at most one** instance named `smok-bot-vps` and checks for an existing one first, so re-runs are safe.

## One-time setup

1. **OCI account** — sign up at oracle.com/cloud/free (card required for verification, no charge for Always Free resources). Keep total A1 usage ≤ **2 OCPU / 12 GB** per tenancy.
2. **OCI CLI** — install, then configure credentials once:
   - Windows: `pip install oci-cli` (or `winget install Oracle.OCI`)
   - Linux/macOS: `bash -c "$(curl -L https://raw.githubusercontent.com/oracle/oci-cli/master/scripts/install/install.sh)"`
   - Then: `oci setup config` (creates `~/.oci/config`)
3. **SSH key pair:** `ssh-keygen -t ed25519` (script defaults to `~/.ssh/id_ed25519.pub`)

## Run it

```bash
python oracle_vps.py --dry-run     # preview the exact launch it would do
python oracle_vps.py               # auto-discover IDs, retry until success
python oracle_vps.py --max-hours 12 --interval 45
python oracle_vps.py --auto-network   # also create VCN/subnet if your tenancy has none
```

Keep the terminal open while it hunts (or run it on any always-on machine / in tmux / a PowerShell window). Optional success ping: set `DISCORD_WEBHOOK_URL` (see `.env.example`) and you’ll get a Discord DM-style webhook message with the VM’s public IP the moment capacity opens.

Explicit IDs can be passed or put in the environment (`.env.example` lists them): compartment, availability domain, subnet, image. With none given, the script auto-discovers the root compartment, first availability domain, an Ubuntu 24.04 A1 image, and a public subnet.

Defaults: **1 OCPU / 6 GB**, display name `smok-bot-vps` — easily enough for the SMOK-BOT Discord bot.

## Run the hunter on Railway instead of your PC

Creates a 24/7 hunter service so your PC can be off. Secrets live **only** in Railway Variables (never in git):

1. This repo ships **`Dockerfile.hunter`** (Python + OCI CLI + entrypoint). In the Railway service settings set **Dockerfile Path = `Dockerfile.hunter`** (there is intentionally no root `Dockerfile`, so Railway’s Python auto-detection doesn’t fight it). The entrypoint writes your SSH public key from `OCI_SSH_PUBLIC_KEY`, and the script materializes `~/.oci/config` + API key from the env vars below. (Or run the script on any always-on Linux box with `pip install oci-cli`.)
2. Set variables: `OCI_TENANCY_OCID`, `OCI_USER_OCID`, `OCI_FINGERPRINT`, `OCI_REGION=ap-hyderabad-1`, `OCI_KEY_CONTENT` (PEM with `\n` escapes), `OCI_SSH_PUBLIC_KEY` (contents of `~/.ssh/id_ed25519.pub`), `DISCORD_WEBHOOK_URL` (optional). Keep **replicas = 1**; delete the service after the VM is created to stop billing.
3. On startup the script materializes `~/.oci/config` + key from those env vars (`ensure_oci_config_from_env`) — existing files are never overwritten, values are never printed.
4. Test the webhook anytime: `python oracle_vps.py --test-webhook`

## After the VM appears

SSH in and deploy SMOK-BOT with Docker Compose:

```bash
ssh -i ~/.ssh/id_ed25519 ubuntu@<PUBLIC_IP>
sudo apt update && sudo apt install -y git docker.io docker-compose-v2   # Ubuntu images
git clone https://github.com/fxmt4nk-cpu/smok-discord.git
cd smok-discord && cp .env.example .env   # fill in your bot token
docker compose up -d --build
```

No inbound ports are needed by the bot (outbound gateway only). Enable the Members + Message Content intents in the Discord Developer Portal for full features.

## Safety

- Never launches duplicates (checks by display name first; terminated instances are ignored).
- Aborts instead of looping forever on credential/config errors (override with `--retry-all`).
- Never deletes anything. Ctrl+C stops cleanly.
- `.gitignore` keeps keys/configs/env files out of git — never commit `~/.oci/*`, `*.pem`, or `.env`.
