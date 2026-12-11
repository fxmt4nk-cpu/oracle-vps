#!/usr/bin/env python3
"""
oracle-vps — automatically grab an Oracle Cloud Always Free ARM VM
(VM.Standard.A1.Flex) by retrying the launch until capacity frees up.

Why: Always Free A1 shapes are the most capacity-starved VMs in OCI. Manual
"Create instance" attempts usually fail with "Out of host capacity". This
script retries politely (default every 60s) until one launch succeeds, then
stops. It launches at most ONE instance (fixed display name) and first checks
whether that instance already exists, so re-runs are safe.

Prerequisites (one time):
  1. Install the OCI CLI:  https://docs.oracle.com/iaas/Content/API/SDKHEAD/create-oci-cli-config.htm
       Windows:  pip install oci-cli   (or winget install Oracle.OCI)
       Linux/macOS: bash -c "$(curl -L https://raw.githubusercontent.com/oracle/oci-cli/master/scripts/install/install.sh)"
  2. Configure credentials:  oci setup config   (creates ~/.oci/config)
  3. SSH key pair:  ssh-keygen -t ed25519    (uses ~/.ssh/id_ed25519.pub by default)

Usage:
  python oracle_vps.py --dry-run                      # show what would happen
  python oracle_vps.py                                # auto-discover IDs, then retry until success
  python oracle_vps.py --max-hours 12 --interval 45   # give up after 12 hours
  python oracle_vps.py --auto-network                 # also create VCN/subnet if none is found

Environment overrides: OCI_PROFILE, OCI_COMPARTMENT_ID, OCI_SUBNET_ID,
OCI_IMAGE_ID, OCI_AVAILABILITY_DOMAIN, OCI_REGION, DISCORD_WEBHOOK_URL.
Keep total Always Free A1 usage <= 2 OCPU / 12 GB across the whole tenancy.
"""

import argparse
import configparser
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

SHAPE = "VM.Standard.A1.Flex"
CAPACITY_MARKERS = ("out of host capacity", "serviceunavailable", "service unavailable",
                    "internal server error", "capacity", "500")
FATAL_MARKERS = ("invalidauthentication", "notauthenticated", "authentication was not provided",
                 "notauthorized", "not authorized", "invalidparameter",
                 "missingparameter", "invalidsshkey", "credentials", "config file", "profile",
                 "no such option", "invalid value for", "no such file or directory")


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def error_summary(text):
    """Pull the real OCI error message out of CLI output (skipping warnings)."""
    m = re.search(r'"message"\s*:\s*"([^"]+)"', text or "")
    if m:
        return m.group(1)[:300]
    m = re.search(r"Error:\s*(.+)", text or "")
    if m:
        return " ".join(m.group(1).split())[:300]
    return " ".join((text or "").split())[-300:]


def run_oci(args, profile=None):
    """Run an oci CLI command, return (returncode, stdout, stderr)."""
    cmd = ["oci"] + (["--profile", profile] if profile else []) + args
    env = {**os.environ, "OCI_CLI_SUPPRESS_FILE_PERMISSIONS_WARNING": "1"}
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=240)
    except subprocess.TimeoutExpired:
        # A hung OCI CLI call must never freeze the hunt forever (seen on Railway:
        # one launch call never returned and attempts stopped for days).
        return 124, "", "oci command timed out after 240s"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def run_oci_json(args, profile=None):
    code, out, err = run_oci(args, profile)
    if code != 0:
        raise RuntimeError(f"oci {' '.join(args[:3])} failed ({code}): {(err or out)[:500]}")
    if not (out or "").strip():
        return {"data": []}  # OCI CLI prints nothing for some empty filtered lists
    return json.loads(out)


def read_profile_tenancy(profile):
    """Best-effort: tenancy OCID from ~/.oci/config [DEFAULT]-style profile."""
    cfg_path = Path.home() / ".oci" / "config"
    if not cfg_path.exists():
        return None
    parser = configparser.RawConfigParser()
    parser.optionxform = str
    parser.read(cfg_path, encoding="utf-8")
    section = profile or "DEFAULT"
    if parser.has_option(section, "tenancy"):
        return parser.get(section, "tenancy").strip()
    return None


def ensure_oci_config_from_env(profile="DEFAULT"):
    """Materialize ~/.oci/config + API key from env vars when they are missing.

    Lets the script run unattended (e.g. on Railway) with secrets supplied via
    environment variables (OCI_TENANCY_OCID, OCI_USER_OCID, OCI_FINGERPRINT,
    OCI_KEY_CONTENT with \n escapes, OCI_REGION) instead of an interactive
    `oci setup config`. Never overwrites existing files; never prints values.
    """
    oci_dir = Path.home() / ".oci"
    config_path = oci_dir / "config"
    key_path = oci_dir / "oci_api_key.pem"
    if config_path.exists():
        try:
            os.chmod(config_path, 0o600)  # OCI CLI warns/refuses on world-readable config
        except OSError:
            pass
    if config_path.exists() and key_path.exists():
        return
    key_content = os.environ.get("OCI_KEY_CONTENT") or ""
    if key_content and not key_path.exists():
        oci_dir.mkdir(parents=True, exist_ok=True)
        key_path.write_text(key_content.replace("\\n", "\n"), encoding="utf-8")
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
        log("Wrote OCI API key from OCI_KEY_CONTENT env var (value not printed).")
    tenancy = os.environ.get("OCI_TENANCY_OCID") or ""
    user = os.environ.get("OCI_USER_OCID") or ""
    fingerprint = os.environ.get("OCI_FINGERPRINT") or ""
    if tenancy and user and fingerprint and not config_path.exists():
        oci_dir.mkdir(parents=True, exist_ok=True)
        region = os.environ.get("OCI_REGION") or "ap-hyderabad-1"
        config_path.write_text(
            f"[{profile or 'DEFAULT'}]\n"
            f"user={user}\n"
            f"fingerprint={fingerprint}\n"
            f"tenancy={tenancy}\n"
            f"region={region}\n"
            f"key_file={key_path}\n",
            encoding="utf-8")
        try:
            os.chmod(config_path, 0o600)
        except OSError:
            pass
        log("Wrote ~/.oci/config from environment variables (values not printed).")


def discover_compartment(profile, given):
    if given:
        return given
    tenancy = read_profile_tenancy(profile)
    if tenancy:
        log(f"Compartment: using tenancy (root) {tenancy}")
        return tenancy
    raise SystemExit("ERROR: no compartment ID. Pass --compartment-id or set OCI_COMPARTMENT_ID "
                     "(or configure tenancy in ~/.oci/config via 'oci setup config').")


def first_available_domain(profile, compartment_id, given):
    if given:
        return given
    data = run_oci_json(["iam", "availability-domain", "list", "--compartment-id", compartment_id], profile)
    names = [d["name"] for d in data.get("data", []) if d.get("name")]
    if not names:
        raise SystemExit("ERROR: no availability domains returned. Check OCI credentials/tenancy.")
    log(f"Availability domains: {names} (will try in order)")
    return names  # caller handles list


def discover_image(profile, compartment_id, given):
    if given:
        return given
    # NOTE: OCI names the OS "Canonical Ubuntu" (not "Ubuntu") — a plain
    # --operating-system Ubuntu filter matches nothing and the CLI prints
    # empty stdout. Try the exact name first, then fall back to a client-side
    # scan of all images (preferring Ubuntu 24.04 aarch64 for ARM shapes).
    try:
        data = run_oci_json(
            ["compute", "image", "list", "--compartment-id", compartment_id,
             "--operating-system", "Canonical Ubuntu", "--operating-system-version", "24.04",
             "--shape", SHAPE], profile)
        for img in data.get("data", []):
            if img.get("lifecycle-state") == "AVAILABLE" and img.get("id"):
                log(f"Image: {img.get('display-name', img['id'])}")
                return img["id"]
    except Exception:
        pass
    data = run_oci_json(
        ["compute", "image", "list", "--compartment-id", compartment_id, "--all"], profile)
    ubuntu = [i for i in data.get("data", [])
              if "ubuntu" in (i.get("operating-system") or "").lower()
              and i.get("lifecycle-state") == "AVAILABLE" and i.get("id")]
    ubuntu.sort(key=lambda i: i.get("display-name") or "", reverse=True)  # newest first

    def pick(pred):
        for img in ubuntu:
            if pred(img):
                return img
        return None

    chosen = (pick(lambda i: str(i.get("operating-system-version", "")).startswith("24.04")
                    and "aarch64" in (i.get("display-name") or "")
                    and "Minimal" not in (i.get("display-name") or ""))
              or pick(lambda i: str(i.get("operating-system-version", "")).startswith("24.04")
                      and "aarch64" in (i.get("display-name") or ""))
              or pick(lambda i: "aarch64" in (i.get("display-name") or ""))
              or (ubuntu[0] if ubuntu else None))
    if chosen:
        log(f"Image (fallback scan): {chosen.get('display-name', chosen['id'])}")
        return chosen["id"]
    raise SystemExit("ERROR: no available Ubuntu image found for VM.Standard.A1.Flex. "
                     "Pass --image-id (see: oci compute image list --compartment-id <id> --all)")


def discover_subnet(profile, compartment_id, availability_domain):
    # OCI CLI 3.98 dropped --availability-domain on subnet list; filter client-side.
    data = run_oci_json(
        ["network", "subnet", "list", "--compartment-id", compartment_id], profile)
    subs = [s for s in data.get("data", []) if s.get("lifecycle-state") == "AVAILABLE"]
    # Prefer subnets in the target AD (or regional subnets, which have no AD),
    # then public-IP-allowing subnets, then any.
    subs = [s for s in subs if not s.get("availability-domain")
            or s.get("availability-domain") == availability_domain]
    subs.sort(key=lambda s: (bool(s.get("prohibit-public-ip-on-vnic")), s.get("display-name", "")))
    if subs:
        log(f"Subnet: {subs[0].get('display-name', subs[0]['id'])}")
        return subs[0]["id"]
    return None


def auto_create_network(profile, compartment_id, availability_domain):
    """Create a minimal public VCN stack (VCN, IGW, route, security list, subnet)."""
    log("No subnet found — creating a minimal public network stack (--auto-network)...")

    def created(args):
        out = run_oci_json(args, profile)
        return out["data"]["id"]

    vcn = created(["network", "vcn", "create", "--compartment-id", compartment_id,
                   "--cidr-block", "10.0.0.0/16", "--display-name", "smok-vps-vcn", "--dns-label", "smokvps"])
    igw = created(["network", "internet-gateway", "create", "--compartment-id", compartment_id,
                   "--vcn-id", vcn, "--display-name", "smok-vps-igw", "--is-enabled", "true"])
    rt = created(["network", "route-table", "create", "--compartment-id", compartment_id,
                  "--vcn-id", vcn, "--display-name", "smok-vps-rt",
                  "--route-rules", json.dumps([{"cidr-block": "0.0.0.0/0", "network-entity-id": igw}])])
    sl = created(["network", "security-list", "create", "--compartment-id", compartment_id,
                  "--vcn-id", vcn, "--display-name", "smok-vps-sl",
                  "--ingress-security-rules",
                  json.dumps([{"protocol": "6", "source": "0.0.0.0/0",
                               "tcp-options": {"destination-port-range": {"min": 22, "max": 22}}}]),
                  "--egress-security-rules", json.dumps([{"protocol": "all", "destination": "0.0.0.0/0"}])])
    subnet = created(["network", "subnet", "create", "--compartment-id", compartment_id,
                      "--vcn-id", vcn, "--cidr-block", "10.0.1.0/24", "--display-name", "smok-vps-subnet",
                      "--availability-domain", availability_domain, "--route-table-id", rt,
                      "--security-list-ids", json.dumps([sl]), "--prohibit-public-ip-on-vnic", "false"])
    log(f"Network ready: subnet {subnet}")
    return subnet


def existing_instance(profile, compartment_id, display_name):
    try:
        data = run_oci_json(
            ["compute", "instance", "list", "--compartment-id", compartment_id,
             "--display-name", display_name], profile)
    except Exception:
        return None
    for inst in data.get("data", []):
        if inst.get("lifecycle-state") not in ("TERMINATED", "TERMINATING"):
            return inst
    return None


def launch_args(a, compartment_id, availability_domain, subnet_id, image_id):
    return [
        "compute", "instance", "launch",
        "--compartment-id", compartment_id,
        "--availability-domain", availability_domain,
        "--shape", a.shape,
        "--shape-config", json.dumps({"ocpus": a.ocpus, "memoryInGBs": a.memory}),
        "--image-id", image_id,
        "--subnet-id", subnet_id,
        "--display-name", a.display_name,
        "--ssh-authorized-keys-file", str(a.ssh_key),
        "--freeform-tags", json.dumps({"created-by": "oracle-vps-script", "purpose": "smok-bot-host"}),
    ]


def get_public_ip(profile, compartment_id, instance_id):
    try:
        data = run_oci_json(
            ["network", "vnic", "list", "--compartment-id", compartment_id,
             "--instance-id", instance_id], profile)
        for vnic in data.get("data", []):
            for key in ("public-ip", "publicIp"):
                if vnic.get(key):
                    return vnic[key]
    except Exception:
        pass
    return None


def notify(webhook_url, text):
    if not webhook_url:
        return
    try:
        payload = json.dumps({"content": text}).encode()
        req = urllib.request.Request(webhook_url, data=payload,
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": "SMOK-Hunter/1.0"}, method="POST")
        urllib.request.urlopen(req, timeout=15)
        log("Discord notification sent.")
    except Exception as exc:
        log(f"Discord notification failed (continuing): {exc}")


def main():
    p = argparse.ArgumentParser(description="Retry-loop launcher for an Oracle Always Free A1 VM until capacity opens.")
    p.add_argument("--profile", default=os.environ.get("OCI_PROFILE") or None, help="OCI CLI profile (default: CLI default)")
    p.add_argument("--compartment-id", default=os.environ.get("OCI_COMPARTMENT_ID") or None)
    p.add_argument("--availability-domain", default=os.environ.get("OCI_AVAILABILITY_DOMAIN") or None)
    p.add_argument("--subnet-id", default=os.environ.get("OCI_SUBNET_ID") or None)
    p.add_argument("--image-id", default=os.environ.get("OCI_IMAGE_ID") or None)
    p.add_argument("--shape", default=SHAPE)
    p.add_argument("--ocpus", type=float, default=1.0, help="OCPU count (Always Free total must stay <= 2)")
    p.add_argument("--memory", type=float, default=6.0, help="Memory GB (Always Free total must stay <= 12)")
    p.add_argument("--display-name", default="smok-bot-vps")
    p.add_argument("--ssh-key", default=str(Path.home() / ".ssh" / "id_ed25519.pub"), help="Path to SSH PUBLIC key (.pub)")
    p.add_argument("--interval", type=int, default=60, help="Seconds between attempts (default 60, +jitter)")
    p.add_argument("--max-attempts", type=int, default=0, help="0 = unlimited attempts until success")
    p.add_argument("--max-hours", type=float, default=0, help="0 = no time limit")
    p.add_argument("--auto-network", action="store_true", help="Create VCN/subnet automatically if none found")
    p.add_argument("--retry-all", action="store_true", help="Retry even on non-capacity errors (not recommended)")
    p.add_argument("--dry-run", action="store_true", help="Print the planned launch and exit")
    p.add_argument("--webhook-url", default=os.environ.get("DISCORD_WEBHOOK_URL") or None,
                   help="Discord webhook URL for success notification (or set DISCORD_WEBHOOK_URL)")
    p.add_argument("--test-webhook", action="store_true",
                   help="Send one test message to the webhook URL and exit")
    a = p.parse_args()

    if a.ocpus > 2 or a.memory > 12:
        print("WARNING: requested shape exceeds Always Free allowance alone (2 OCPU / 12 GB total "
              "per tenancy). Extra A1 capacity may be deleted after trial — reduce --ocpus/--memory.", flush=True)

    if a.test_webhook:
        if not a.webhook_url:
            print("ERROR: no webhook URL. Set DISCORD_WEBHOOK_URL env var or pass --webhook-url.", flush=True)
            return 1
        notify(a.webhook_url, "✅ SMOK-BOT hunter test ping — webhook connected. "
                              "You will get the next message here when the Oracle VM is created.")
        return 0

    profile = a.profile
    if not a.dry_run and not Path(a.ssh_key).expanduser().exists():
        print(f"\nERROR: SSH public key file not found: {a.ssh_key}\n"
              "On Railway: set the OCI_SSH_PUBLIC_KEY variable to the contents of your local "
              "id_ed25519.pub (the entrypoint writes it to that path), then redeploy.\n"
              "Locally: generate one with `ssh-keygen -t ed25519` or pass --ssh-key <path-to-.pub>.", flush=True)
        return 1
    ensure_oci_config_from_env(profile or "DEFAULT")
    compartment_id = discover_compartment(profile, a.compartment_id)
    try:
        domains = first_available_domain(profile, compartment_id, a.availability_domain)
        if isinstance(domains, str):
            domains = [domains]
        image_id = discover_image(profile, compartment_id, a.image_id)
        subnet_id = a.subnet_id
        if not subnet_id:
            subnet_id = discover_subnet(profile, compartment_id, domains[0])
        if not subnet_id and a.auto_network:
            subnet_id = auto_create_network(profile, compartment_id, domains[0])
    except RuntimeError as exc:
        print(f"\nOCI discovery failed: {exc}\n")
        if "NotAuthenticated" not in str(exc):
            print("This does not look like an authentication error. Fix the failing command/IDs above, "
                  "then re-run with --dry-run.", flush=True)
            return 1
        print("Most likely cause: NotAuthenticated — the API key pair in ~/.oci/config does not match "
              "the key registered in the OCI console. Fix:\n"
              "  1) Run `oci setup config` and complete every prompt.\n"
              "  2) Add the generated PUBLIC key (~/.oci/oci_api_key_public.pem) in the console: "
              "profile > My profile > API keys > Add API key.\n"
              "  3) Confirm key_file in ~/.oci/config points at the matching private key.\n"
              "  4) Test authentication: oci iam region-subscription list\n"
              "Then re-run this script with --dry-run.", flush=True)
        return 1
    if not subnet_id:
        raise SystemExit("ERROR: no subnet available. Pass --subnet-id, or re-run with --auto-network "
                         "to create a minimal public network automatically.")

    existing = existing_instance(profile, compartment_id, a.display_name)
    if existing:
        log(f"Instance '{a.display_name}' already exists (state={existing.get('lifecycle-state')}, id={existing.get('id')}). Nothing to do.")
        return 0

    deadline = datetime.now() + timedelta(hours=a.max_hours) if a.max_hours > 0 else None
    attempt = 0
    while True:
        attempt += 1
        domain = domains[(attempt - 1) % len(domains)]
        args = launch_args(a, compartment_id, domain, subnet_id, image_id)
        if a.dry_run:
            print("\nDRY RUN — would execute:\n  oci " + " ".join(
                f'"{x}"' if (" " in x or "{" in x) else x for x in args))
            print(f"\nCompartment: {compartment_id}\nAvailability domain(s): {domains}\nImage: {image_id}\nSubnet: {subnet_id}")
            return 0

        log(f"Attempt {attempt}: launching '{a.display_name}' ({a.ocpus} OCPU / {a.memory} GB) in {domain}...")
        code, out, err = run_oci(args, profile)
        text = (out + "\n" + err)
        if code == 0:
            try:
                inst = json.loads(out)["data"]
                inst_id = inst.get("id", "")
            except Exception:
                inst_id = ""
            log(f"SUCCESS: instance launched (id={inst_id}). Waiting for a public IP...")
            ip = None
            for _ in range(30):
                ip = get_public_ip(profile, compartment_id, inst_id) if inst_id else None
                if ip:
                    break
                time.sleep(10)
            log(f"Instance '{a.display_name}' is up! Public IP: {ip or '(check console)'}")
            log(f"SSH: ssh -i {str(a.ssh_key).replace('.pub', '')} ubuntu@{ip}" if ip else "SSH: see the OCI console for the public IP.")
            notify(a.webhook_url, f"✅ Oracle VPS ready!\nName: `{a.display_name}`\nPublic IP: `{ip or 'check console'}`\nInstance ID: `{inst_id}`")
            return 0

        low = text.lower()
        is_capacity = any(m in low for m in CAPACITY_MARKERS)
        is_fatal = (not is_capacity) and any(m in low for m in FATAL_MARKERS)
        is_throttled = any(m in low for m in ("too many requests", "429", "rate limit", "throttl", "timed out"))
        snippet = error_summary(text)
        if is_fatal and not a.retry_all:
            log(f"Non-capacity error on attempt {attempt} — aborting (fix config/credentials, or pass --retry-all):\n{snippet}")
            return 1
        log(f"Attempt {attempt} failed ({'capacity' if is_capacity else 'throttled' if is_throttled else 'other'}): {snippet}")

        if a.max_attempts and attempt >= a.max_attempts:
            log(f"Giving up after {attempt} attempts. Re-run to continue trying.")
            return 1
        if deadline and datetime.now() >= deadline:
            log("Time limit reached. Re-run to continue trying.")
            return 1
        # Throttled by the tenant API: back off hard so we don't stay rate-limited.
        # Plain capacity: keep the normal cadence to catch brief openings.
        wait = (max(a.interval * 4, 240) if is_throttled else a.interval) + random.randint(0, 15)
        log(f"No capacity yet — retrying in {wait}s (Ctrl+C to stop)...")
        try:
            time.sleep(wait)
        except KeyboardInterrupt:
            log("Stopped by user. No instance was created by this attempt.")
            return 130


if __name__ == "__main__":
    sys.exit(main())
