# Deployment

The app is one process (API + workers + static workbench) with a SQLite file and a data directory. No Docker is required.

## Anywhere with Python 3.11+ (VM, Render, Railway, Fly machine, EC2)

```bash
git clone https://github.com/lokeshdeep42/scale_project && cd scale_project
python -m pip install -r requirements.txt
export CORE_URL=https://d1zpa9eaxy19y4.cloudfront.net/core CORE_USER=sandbox CORE_PASSWORD=<from the brief>
export ENABLE_EVAL_HOOK=1 COPILOT_DATA_DIR=/var/data COPILOT_WORKERS=2
python -m uvicorn copilot.main:app --host 0.0.0.0 --port 8000
```

Put it behind TLS (the platform's HTTPS terminator, Caddy or nginx). If a reverse proxy is used, forward `X-Forwarded-Proto` and
`X-Forwarded-Host`: the eval hook builds its absolute `status_url` from them.

Sizing: >= 2 GB RAM (the OCR models are loaded in-process), 2 vCPU, persistent disk for `COPILOT_DATA_DIR` (database, uploads,
page images, OCR cache). One worker thread processes a claim in about 15 s; `COPILOT_WORKERS` = number of claims in parallel.

Render: `render.yaml` in the repo root is a blueprint (native Python runtime). Set `CORE_USER` / `CORE_PASSWORD` in the dashboard.

## Oracle Cloud Always Free (free, India home region)

Script: `scripts/deploy/oracle_setup.sh` (Ubuntu 22.04/24.04, ARM or x86). It installs Python deps and Caddy, creates a `starr`
service user, writes secrets to `/etc/starr-copilot.env` (mode 640, never in git), runs the app under systemd on `127.0.0.1:8000`,
fronts it with Caddy (HTTPS when `DOMAIN` is set), and opens 80/443 in the host firewall. Re-running is safe.

1. Create an Always Free instance in the tenancy's home region (`ap-hyderabad-1` or `ap-mumbai-1`; A1 is free only there):
   shape `VM.Standard.A1.Flex`, 2-4 OCPU, 12-24 GB RAM, Ubuntu image, your SSH key. (The 1 GB x86 `E2.1.Micro` shape is too
   small for the OCR models.) A1 is often "Out of capacity"; instead of retrying in the console, run
   `scripts/deploy/oci_launch_a1.py` (needs `pip install oci` and an API key in `~/.oci/config`). It creates the VCN, internet
   gateway, route, ingress 80/443 and a public subnet once, then retries the launch every 60-90 s (2/12, then 1/6) and prints
   the public IP. It refuses non-free shapes and non-home regions. With the script, step 2 is already done.
2. In the console add ingress rules to the VCN security list: TCP 80 and 443 from `0.0.0.0/0` (cannot be done from inside the VM).
3. Optional HTTPS: create a free hostname at duckdns.org pointing at the VM's public IP.
4. On the VM:

```bash
git clone https://github.com/lokeshdeep42/scale_project && cd scale_project
sudo DOMAIN=<name>.duckdns.org bash scripts/deploy/oracle_setup.sh   # omit DOMAIN for plain HTTP
```

   It prompts silently for the SOAP core username and password and prints a generated workbench token once.
5. Verify: `curl https://<host>/healthz`, then the hook call from the Verify section above.
6. Later: `sudo bash /opt/starr-copilot/scripts/deploy/oracle_setup.sh update` pulls `main` and restarts.

Logs: `journalctl -u starr-copilot -f`. The hook stays unauthenticated by design; the workbench API needs the bearer token.

## Hugging Face Spaces (free, demo environment)

Files: `deploy/huggingface/Dockerfile` and `deploy/huggingface/README.md` (the Space card). The Space repo contains only those two
files; the Dockerfile clones this public repository at build time, so no credentials or code are copied by hand. (A Dockerfile is
used here only because Spaces require one; it is not the on-prem Docker Compose bonus.)

1. Create a Space: SDK **Docker**, hardware **CPU basic (free, 16 GB)**, visibility Public.
2. Add the two files at the Space repo root (web editor: Files > Add file > Create a new file), with `README.md` and `Dockerfile` content from `deploy/huggingface/`.
3. Space Settings > Variables and secrets: add secrets `CORE_USER` and `CORE_PASSWORD`. Optional variable `PUBLIC_BASE_URL=https://<owner>-<space>.hf.space` pins the origin used in the hook's `status_url`.
4. Wait for the build, then `curl https://<owner>-<space>.hf.space/healthz`.

Limits: the disk is ephemeral (database and audit log reset on rebuild or restart), the Space sleeps after inactivity (open it before the
test window), and the region is US/EU, so this is a demo environment, not the data-residency target. To deploy a new commit use
Settings > Factory rebuild.

## Verify

```bash
curl https://<host>/healthz      # {"ok":true,"eval_hook":true,"ocr":"rapidocr",...}
curl -X POST https://<host>/api/eval/claims -H 'content-type: application/json' \
  -d '{"claim_id":"T1","policy_number":"STH2400074","files":["https://.../scan_01.pdf", "..."],"network":true}'
curl https://<host>/api/eval/claims/T1
```

## Production notes (data residency)

Deploy inside Starr's own AWS account in `ap-south-1` (Mumbai) or Azure Central India; the Render blueprint above is for the
demo/evaluation environment. Keep `LLM_PROVIDER=none` or `bedrock` with `AWS_REGION=ap-south-1`; see
`docs/M1_DISCOVERY_ARCHITECTURE_ROLLOUT.md` section 3. Set `WORKBENCH_TOKEN` (or put the workbench behind SSO) - the eval hook
is intentionally unauthenticated and exists only when `ENABLE_EVAL_HOOK=1`.
