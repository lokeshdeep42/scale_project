#!/usr/bin/env bash
# Switch on HTTPS and the optional Sarvam features on a VM set up by oracle_setup.sh.
#
#   sudo bash /opt/starr-copilot/scripts/deploy/enable_extras.sh
#
# Asks before each step; press Enter to skip one. The API key is typed here, hidden, and stored only in
# /etc/starr-copilot.env (readable by root and the service user). It is never printed, logged or passed on a command line.
# Safe to run again, for example to replace the key.
set -euo pipefail

ENV_FILE=/etc/starr-copilot.env
SERVICE=starr-copilot
APP_USER=starr
CADDYFILE=/etc/caddy/Caddyfile
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
[ -f "$ENV_FILE" ] || { echo "$ENV_FILE not found: run oracle_setup.sh first" >&2; exit 1; }

ask() { local a; read -r -p "$1 [y/N] " a; [[ "$a" =~ ^[Yy] ]]; }
set_env() {   # set_env NAME VALUE: replace or add one line (printf is a shell builtin, so the value never shows up in `ps`)
  local tmp; tmp="$(mktemp "$ENV_FILE.XXXXXX")"          # mktemp creates it with mode 600
  grep -v "^$1=" "$ENV_FILE" > "$tmp" || true
  printf '%s=%s\n' "$1" "$2" >> "$tmp"
  chown root:"$APP_USER" "$tmp"; chmod 640 "$tmp"; mv "$tmp" "$ENV_FILE"
}

# ------------------------------------------------------------------------------------------------ Sarvam
if ask "Use Sarvam for clause suggestions? Diagnosis, procedure and history text goes to Sarvam (sample data only)."; then
  read -r -s -p "Sarvam API key (hidden; Enter keeps the stored one): " KEY; echo
  if [ -n "$KEY" ]; then
    [[ "$KEY" =~ ^[A-Za-z0-9_-]{16,200}$ ]] || { echo "That does not look like an API key. Nothing changed." >&2; exit 1; }
    set_env SARVAM_API_KEY "$KEY"
  fi
  unset KEY
  grep -q '^SARVAM_API_KEY=.' "$ENV_FILE" || { echo "No key stored. Nothing switched on." >&2; exit 1; }
  set_env LLM_PROVIDER sarvam
  if ask "Also let Sarvam read Hindi pages? Page images are sent (sample data only)."; then set_env HINDI_READER sarvam; else set_env HINDI_READER none; fi
  systemctl restart "$SERVICE"      # queued claims are kept in the database and resume
fi

# ------------------------------------------------------------------------------------------------ HTTPS
IP="$(curl -fsS -m 10 https://api.ipify.org || true)"
HOST="${DOMAIN:-${IP//./-}.sslip.io}"
echo
echo "HTTPS uses a free certificate from Let's Encrypt for $HOST."
echo "By continuing you accept its subscriber agreement: https://letsencrypt.org/repository/"
if ask "Set up HTTPS?"; then
  cp "$CADDYFILE" "$CADDYFILE.bak"
  cat > "$CADDYFILE" <<CADDY
(copilot) {
	encode gzip
	request_body {
		max_size 100MB
	}
	reverse_proxy 127.0.0.1:8000 {
		header_up X-Forwarded-Proto {scheme}
		header_up X-Forwarded-Host {host}
	}
}
$HOST {
	import copilot
}
# the plain address keeps working for links handed out earlier
:80 {
	import copilot
}
CADDY
  if caddy validate --config "$CADDYFILE" --adapter caddyfile >/dev/null 2>&1 && systemctl reload caddy; then
    for _ in $(seq 1 30); do curl -fsS -m 5 "https://$HOST/healthz" >/dev/null 2>&1 && break; sleep 3; done
  fi
  if curl -fsS -m 10 "https://$HOST/healthz" >/dev/null 2>&1; then
    echo "HTTPS works: https://$HOST"
  else
    echo "HTTPS did not come up; restoring the previous web setup. See: journalctl -u caddy -n 50" >&2
    cp "$CADDYFILE.bak" "$CADDYFILE"; systemctl reload caddy
  fi
fi

echo
for _ in $(seq 1 30); do H="$(curl -fsS -m 3 http://127.0.0.1:8000/healthz 2>/dev/null || true)"; [ -n "$H" ] && break; sleep 2; done
echo "Status: ${H:-the app is not answering yet; try again in a minute}"
