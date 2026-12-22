#!/usr/bin/env bash
# Provision the Starr claims copilot on an Oracle Cloud Always Free VM (Ubuntu 22.04 / 24.04, ARM or x86).
#
#   sudo DOMAIN=starr-demo.duckdns.org bash oracle_setup.sh          # HTTPS via Caddy + Let's Encrypt
#   sudo bash oracle_setup.sh                                        # no domain: plain HTTP on port 80
#   sudo bash oracle_setup.sh update                                 # pull latest code, reinstall deps, restart
#
# Optional environment:
#   DOMAIN            public hostname pointing at this VM (needed for HTTPS)
#   CORE_USER / CORE_PASSWORD   SOAP sandbox credentials (prompted silently if unset on first run)
#   WORKBENCH_TOKEN   officer workbench bearer token (generated if unset on first run)
#   REPO_URL, BRANCH  defaults: https://github.com/lokeshdeep42/scale_project.git, main
#   COPILOT_WORKERS   claims processed in parallel (default: min(cores, 3))
#
# Secrets live only in /etc/starr-copilot.env (mode 600); they are never written to the repo or to logs.
# Idempotent: safe to re-run.
set -euo pipefail

APP_USER=starr
APP_DIR=/opt/starr-copilot
DATA_DIR=/var/lib/starr-copilot
ENV_FILE=/etc/starr-copilot.env
SERVICE=starr-copilot
REPO_URL="${REPO_URL:-https://github.com/lokeshdeep42/scale_project.git}"
BRANCH="${BRANCH:-main}"
MODE="${1:-install}"

log()  { printf '\n==> %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "run as root: sudo bash $0"
export DEBIAN_FRONTEND=noninteractive

install_code() {
  if [ -d "$APP_DIR/.git" ]; then
    log "Updating code"
    sudo -u "$APP_USER" git -C "$APP_DIR" fetch --quiet origin "$BRANCH"
    sudo -u "$APP_USER" git -C "$APP_DIR" reset --hard "origin/$BRANCH"
  else
    log "Cloning $REPO_URL"
    git clone --quiet --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
    chown -R "$APP_USER:$APP_USER" "$APP_DIR"
  fi
  log "Installing Python dependencies (first run downloads OCR models, takes a few minutes)"
  [ -d "$APP_DIR/.venv" ] || sudo -u "$APP_USER" python3 -m venv "$APP_DIR/.venv"
  sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
  sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"
}

if [ "$MODE" = "update" ]; then
  [ -d "$APP_DIR/.git" ] || die "not installed yet: run without 'update' first"
  install_code
  systemctl restart "$SERVICE"
  log "Updated and restarted"
  systemctl --no-pager --lines=0 status "$SERVICE" || true
  exit 0
fi

# ---------------------------------------------------------------------------------------------- packages
log "Installing system packages"
apt-get update -qq
apt-get install -y -qq git curl openssl ca-certificates python3 python3-venv python3-pip \
  libgl1 libglib2.0-0 debian-keyring debian-archive-keyring apt-transport-https gpg iptables-persistent >/dev/null

if ! command -v caddy >/dev/null 2>&1; then
  log "Installing Caddy"
  curl -fsSL 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -fsSL 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -qq
  apt-get install -y -qq caddy >/dev/null
fi

# ---------------------------------------------------------------------------------------------- swap (small shapes only)
MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$MEM_MB" -lt 3000 ] && ! swapon --show | grep -q .; then
  log "Only ${MEM_MB} MB RAM: adding 4 GB swap (the OCR models want about 2 GB; the 1 GB x86 micro shape is too small to be reliable)"
  fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# ---------------------------------------------------------------------------------------------- user, code
id "$APP_USER" >/dev/null 2>&1 || useradd --system --create-home --home-dir "/home/$APP_USER" --shell /usr/sbin/nologin "$APP_USER"
mkdir -p "$DATA_DIR" && chown "$APP_USER:$APP_USER" "$DATA_DIR"
install_code

# ---------------------------------------------------------------------------------------------- config (secrets)
if [ ! -f "$ENV_FILE" ]; then
  log "Writing $ENV_FILE"
  CORE_USER="${CORE_USER:-}"; CORE_PASSWORD="${CORE_PASSWORD:-}"
  if [ -z "$CORE_USER" ];     then read -r -p "SOAP core username: " CORE_USER; fi
  if [ -z "$CORE_PASSWORD" ]; then read -r -s -p "SOAP core password: " CORE_PASSWORD; echo; fi
  [ -n "$CORE_USER" ] && [ -n "$CORE_PASSWORD" ] || die "core credentials are required"
  GENERATED_TOKEN=0
  if [ -z "${WORKBENCH_TOKEN:-}" ]; then WORKBENCH_TOKEN="$(openssl rand -hex 16)"; GENERATED_TOKEN=1; fi
  CORES="$(nproc)"; DEFAULT_WORKERS=$(( CORES < 3 ? CORES : 3 ))
  umask 077
  cat > "$ENV_FILE" <<ENVEOF
ENABLE_EVAL_HOOK=1
CORE_URL=https://d1zpa9eaxy19y4.cloudfront.net/core
CORE_USER=$CORE_USER
CORE_PASSWORD=$CORE_PASSWORD
COPILOT_DATA_DIR=$DATA_DIR
COPILOT_WORKERS=${COPILOT_WORKERS:-$DEFAULT_WORKERS}
WORKBENCH_TOKEN=$WORKBENCH_TOKEN
LLM_PROVIDER=none
ENVEOF
  chown root:"$APP_USER" "$ENV_FILE"; chmod 640 "$ENV_FILE"
  if [ "$GENERATED_TOKEN" -eq 1 ]; then
    printf '\nWorkbench token (needed once in the browser, also stored in %s):\n  %s\n' "$ENV_FILE" "$WORKBENCH_TOKEN"
  fi
else
  log "Keeping existing $ENV_FILE"
fi

# ---------------------------------------------------------------------------------------------- systemd
log "Installing systemd service"
cat > "/etc/systemd/system/$SERVICE.service" <<UNITEOF
[Unit]
Description=Starr claims copilot
After=network-online.target
Wants=network-online.target

[Service]
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$APP_DIR/.venv/bin/python -m uvicorn copilot.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips=127.0.0.1
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ReadWritePaths=$DATA_DIR $APP_DIR

[Install]
WantedBy=multi-user.target
UNITEOF
systemctl daemon-reload
systemctl enable --now "$SERVICE" >/dev/null
systemctl restart "$SERVICE"

# ---------------------------------------------------------------------------------------------- Caddy
log "Configuring Caddy"
if [ -n "${DOMAIN:-}" ]; then
  SITE="$DOMAIN"
else
  SITE=":80"
fi
cat > /etc/caddy/Caddyfile <<CADDYEOF
$SITE {
	encode gzip
	request_body {
		max_size 100MB
	}
	reverse_proxy 127.0.0.1:8000 {
		header_up X-Forwarded-Proto {scheme}
		header_up X-Forwarded-Host {host}
	}
}
CADDYEOF
systemctl enable caddy >/dev/null 2>&1 || true
systemctl restart caddy

# ---------------------------------------------------------------------------------------------- host firewall
# Oracle's Ubuntu images ship iptables rules that reject everything except SSH. Open 80/443 ahead of the REJECT rule.
log "Opening ports 80 and 443 in the host firewall"
for p in 80 443; do
  iptables -C INPUT -p tcp --dport "$p" -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -p tcp --dport "$p" -m state --state NEW -j ACCEPT
done
netfilter-persistent save >/dev/null 2>&1 || true

# ---------------------------------------------------------------------------------------------- verify
log "Waiting for the app (it loads the OCR models on first start)"
OK=0
for _ in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8000/healthz >/dev/null 2>&1; then OK=1; break; fi
  sleep 3
done
if [ "$OK" -eq 1 ]; then
  printf 'healthz: %s\n' "$(curl -fsS http://127.0.0.1:8000/healthz)"
else
  journalctl -u "$SERVICE" --no-pager -n 30 || true
  die "app did not become healthy; see: journalctl -u $SERVICE -f"
fi

if [ -n "${DOMAIN:-}" ]; then
  PUBLIC_URL="https://$DOMAIN"
else
  PUBLIC_URL="http://$(curl -fsS -m 5 https://api.ipify.org 2>/dev/null || echo '<public-ip>')"
fi
cat <<DONE

Done.
  Local health : curl http://127.0.0.1:8000/healthz
  Public URL   : $PUBLIC_URL
  Logs         : journalctl -u $SERVICE -f
  Update later : sudo bash $APP_DIR/scripts/deploy/oracle_setup.sh update

Still to do in the Oracle console (cannot be scripted from inside the VM):
  Networking > Virtual Cloud Networks > your VCN > Security Lists > Default > Add Ingress Rules
  Source CIDR 0.0.0.0/0, TCP, destination ports 80 and 443.
DONE
