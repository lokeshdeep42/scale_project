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
