# Deployment

The app is one process (API + workers + static workbench) with a SQLite file and a data directory. Docker is optional.

## Docker Compose (on-prem)

For a server inside Starr's own network. Needs Docker with Compose v2, 2 vCPU and 2 GB of RAM or more.

```bash
git clone https://github.com/lokeshdeep42/scale_project && cd scale_project
cp .env.example .env            # fill CORE_USER / CORE_PASSWORD; put a value containing $ in single quotes
docker compose up -d --build
docker compose ps               # "healthy" after a few seconds
curl http://127.0.0.1:8000/healthz
```

For an on-prem install also change these in `.env`: `ENABLE_EVAL_HOOK=0` (the hook has no login), `WORKBENCH_TOKEN=<long random
value>`, and `COPILOT_BIND=0.0.0.0` so officers' machines can reach it (the default is this machine only). It serves plain HTTP:
put Starr's TLS proxy in front.

| Task | Command |
|---|---|
| Logs | `docker compose logs -f` |
| Change policy wordings, dated rules or the network-hospital list | edit `data/` on the host (mounted read-only), then `docker compose restart` |
| Upgrade | `git pull && docker compose up -d --build`; claims are kept and unfinished ones are re-queued |
| Back up | `docker compose stop`, then `docker compose cp copilot:/data ./backup`, then `docker compose start` |
| Uninstall | `docker compose down` keeps the claims; `docker compose down -v` **deletes them for good** |

- **Data** lives in the `copilot-data` volume: database, audit log, uploads, page images and OCR cache.
- **Network:** the container only needs to reach the SOAP core (`CORE_URL`), plus `api.sarvam.ai` if the optional
  [Hindi reader](HINDI.md) is on. OCR models are inside the image and onnxruntime's
  usage telemetry is switched off. Building the image needs internet; for a server without it, build elsewhere and move the image
  with `docker save starr-copilot:1.1.0` / `docker load`, then `docker compose up -d --no-build`.
- **Hardening:** unprivileged user, read-only root filesystem, all capabilities dropped, no privilege escalation.
- **One instance only:** SQLite and the in-process queue mean this scales up (`COPILOT_WORKERS`), not out.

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
   shape `VM.Standard.A1.Flex`, 2-4 OCPU, 12-24 GB RAM, Ubuntu image, your SSH key. (The 1 GB x86 `E2.1.Micro` shape,
   launched by `scripts/deploy/oci_launch_micro.py`, works with the swap file the setup script adds, but takes 1 to 1.5 min per claim.) A1 is often "Out of capacity"; instead of retrying in the console, run
   `scripts/deploy/oci_launch_a1.py` (needs `pip install oci` and an API key in `~/.oci/config`). It creates the VCN, internet
   gateway, route, ingress 80/443 and a public subnet once, then retries the launch every 60-90 s (2/12, then 1/6) and prints
   the public IP. It refuses non-free shapes and non-home regions. With the script, step 2 is already done.
2. In the console add ingress rules to the VCN security list: TCP 80 and 443 from `0.0.0.0/0` (cannot be done from inside the VM).
3. Optional HTTPS: create a free hostname at duckdns.org pointing at the VM's public IP, or run `enable_extras.sh` afterwards, which
   uses `<ip-with-dashes>.sslip.io` and needs no sign-up (the live demo does this).
4. On the VM:

```bash
git clone https://github.com/lokeshdeep42/scale_project && cd scale_project
sudo DOMAIN=<name>.duckdns.org bash scripts/deploy/oracle_setup.sh   # omit DOMAIN for plain HTTP
```

   It prompts silently for the SOAP core username and password and prints a generated workbench token once.
5. Verify: `curl https://<host>/healthz`, then the hook call from the Verify section above.
6. Later: `sudo bash /opt/starr-copilot/scripts/deploy/oracle_setup.sh update` pulls `main` and restarts.

Logs: `journalctl -u starr-copilot -f`. The hook stays unauthenticated by design; the workbench API needs the bearer token
while `WORKBENCH_TOKEN` is set. The live demo has it cleared so reviewers can open the workbench without one.

## Sarvam features: key, cost and data

Clause suggestions (`LLM_PROVIDER=sarvam`) and the Hindi reader (`HINDI_READER=sarvam`) share one key. On the VM:

```bash
sudo bash /opt/starr-copilot/scripts/deploy/enable_extras.sh     # asks for the key (hidden), then offers HTTPS
```

- **Key:** stored only in `/etc/starr-copilot.env` (root and the service user can read it). It is sent only to `api.sarvam.ai`
  over HTTPS, and is never logged, returned by an endpoint or sent to the browser. To replace it, make a new key at Sarvam, run
  the script again and delete the old key.
- **Cost:** `SARVAM_DAILY_INR` (5) and `SARVAM_TOTAL_INR` (50) stop paid calls before they are made. Each call is booked at twice
  the list price, to cover GST and price rises. `GET /api/metrics` shows the running total under `external_spend`. A clause
  suggestion costs about INR 0.01 per claim at list price (25 Dec 2026), a Hindi page INR 0.50. Sarvam credits are prepaid; at zero it answers HTTP 402
  and claims are decided without it.
- **Data:** clause suggestions send the policy clauses, the diagnosis, procedure and history (patient name removed), and the
  description of any bill line the rules do not know. Sample data only, unless Starr approves; see [HINDI.md](HINDI.md) for what
  Sarvam publishes about retention and training.

## Hugging Face Spaces (free, demo environment)

Files: `deploy/huggingface/Dockerfile` and `deploy/huggingface/README.md` (the Space card). The Space repo contains only those two
files; the Dockerfile clones this public repository at build time, so no credentials or code are copied by hand. (The on-prem
install uses the `Dockerfile` in the repo root instead.)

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
