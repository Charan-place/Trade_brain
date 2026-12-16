#!/usr/bin/env bash
# Trade Brain on ONE Linux VM for ONE account holder: dashboard + recorder (+ the Groww order server if Groww).
# Replaces Modal. Each person (you, your friend) runs their own VM with their own static IP.
#
# On a fresh Ubuntu 24.04 VM in Mumbai with a static public IPv4, as a normal sudo user:
#   git clone <your repo> ~/trade_brain && cd ~/trade_brain
#   bash deploy/vm_setup.sh <DOMAIN> [upstox|groww]     # broker for real orders; default upstox (free API)
#
# Then fill ~/tbrain-app/app.env (and ~/tbrain-orderserver/.env for Groww) and start the services (printed at the end).
# Safe to re-run: existing env files, keys and certificates are kept.
set -euo pipefail
DOMAIN="${1:?usage: vm_setup.sh <DOMAIN pointing at the static IP of this VM> [upstox|groww]}"
BROKER="${2:-upstox}"
case "$BROKER" in upstox|groww) ;; *) echo "broker must be upstox or groww" >&2; exit 2 ;; esac
REPO="$(cd "$(dirname "$0")/.." && pwd)"
APP="$HOME/tbrain-app"
OSD="$HOME/tbrain-orderserver"

echo "==> 1/6 swap (keeps a 1-2 GB VM alive through memory spikes)"
if ! swapon --show | grep -q .; then
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile >/dev/null
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

if [ "$BROKER" = groww ]; then
  echo "==> 2/6 Groww order server on 127.0.0.1:8443 (Groww sees this VM's public IP; port 8443 stays private)"
  bash "$REPO/deploy/orderserver_setup.sh" 127.0.0.1
else
  echo "==> 2/6 real orders go to Upstox directly from this VM (no order server needed)"
fi

echo "==> 3/6 dashboard + recorder environment"
sudo apt-get install -y python3-venv caddy chrony >/dev/null
mkdir -p "$APP/data" "$APP/secrets" "$APP/state"
chmod 700 "$APP" "$APP/secrets" "$APP/state"
[ -d "$APP/venv" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q -r "$REPO/deploy/requirements.txt"

echo "==> 4/6 $APP/app.env"
if [ ! -f "$APP/app.env" ]; then
  PUBLIC_IP="$(curl -fsS --max-time 5 https://checkip.amazonaws.com 2>/dev/null | tr -d '[:space:]' || true)"
  if [ "$BROKER" = groww ]; then
    TOKEN="$(grep '^TBRAIN_ORDER_SERVER_TOKEN=' "$OSD/.env" | cut -d= -f2-)"
    BROKER_BLOCK="# ---- Real orders: Groww, through the order server on this machine (filled in for you)
TBRAIN_REAL_BROKER=groww
TBRAIN_ORDER_SERVER_URL=https://127.0.0.1:8443
TBRAIN_ORDER_SERVER_TOKEN=$TOKEN
TBRAIN_ORDER_SERVER_CERT_FILE=$OSD/cert.pem"
  else
    BROKER_BLOCK="# ---- Real orders: Upstox, with the same daily Upstox login as the data (free API).
# Register this IP on your Upstox app (My Apps -> Static IPs). Connect checks it.
TBRAIN_REAL_BROKER=upstox
UPSTOX_STATIC_IP=$PUBLIC_IP
UPSTOX_MARKET_PROTECTION=-1
TBRAIN_REAL_STOP_LIMIT_BUFFER_PCT=0"
  fi
  SESSION="$("$APP/venv/bin/python" -c 'import secrets; print(secrets.token_urlsafe(48))')"
  FERNET="$("$APP/venv/bin/python" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
  umask 077
  cat > "$APP/app.env" <<ENV
# ---- Owner: ONE Google account. Same email in both lines.
TBRAIN_PRIVATE_OWNER=1
TBRAIN_OWNER_EMAIL=
TBRAIN_ALLOWED_EMAILS=
TBRAIN_PUBLIC_URL=https://$DOMAIN

# ---- Google sign-in (OAuth client, redirect URI https://$DOMAIN/auth/callback)
GOOGLE_CLIENT_ID=
GOOGLE_CLIENT_SECRET=

# ---- Upstox market data (developer app, redirect URL https://$DOMAIN/upstox/callback)
UPSTOX_API_KEY=
UPSTOX_API_SECRET=
UPSTOX_REDIRECT_URI=https://$DOMAIN/upstox/callback

# ---- MongoDB Atlas (history, Upstox token, execution journal). Use a separate database per person.
MONGODB_URI=
MONGODB_DB=tbrain

# ---- Keys generated on this VM (reusing Modal's TBRAIN_ENCRYPTION_KEY is optional: it only protects the daily Upstox token).
TBRAIN_SESSION_SECRET=$SESSION
TBRAIN_ENCRYPTION_KEY=$FERNET

# ---- Paths and runtime (do not change)
TBRAIN_DATA_DIR=$APP/data
TBRAIN_SECRETS_DIR=$APP/secrets
TBRAIN_STATE_DIR=$APP/state
TBRAIN_FLUSH_S=60
TZ=Asia/Kolkata
PYTHONPATH=$REPO/src

$BROKER_BLOCK

# ---- Real money: start supervised (every entry needs your Approve click, 1 lot, 1 open trade)
TBRAIN_REAL_CONFIRM_EACH=1
TBRAIN_REAL_LOTS=1
TBRAIN_REAL_MAX_OPEN=1
TBRAIN_REAL_DAILY_LOSS_CAP=1000
TBRAIN_REAL_DAILY_LOSS_CAP_MAX=1000

# ---- Copy any other TBRAIN_* engine settings you set on Modal below this line.
ENV
  umask 022
fi

echo "==> 5/6 systemd services"
sudo tee /etc/systemd/system/tbrain-web.service >/dev/null <<UNIT
[Unit]
Description=Trade Brain dashboard (Google sign-in, Upstox/Groww connect, live state)
After=network-online.target tbrain-orderserver.service
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$REPO
EnvironmentFile=$APP/app.env
ExecStart=$APP/venv/bin/python -m tbrain.cli web --hosted --host 127.0.0.1 --port 8765
Restart=always
RestartSec=3
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
UNIT

sudo tee /etc/systemd/system/tbrain-recorder.service >/dev/null <<UNIT
[Unit]
Description=Trade Brain recorder + brain + execution for today (exits if Upstox is not connected)
After=network-online.target tbrain-orderserver.service
Wants=network-online.target

[Service]
Type=simple
User=$USER
WorkingDirectory=$REPO
EnvironmentFile=$APP/app.env
ExecStart=$APP/venv/bin/python -m tbrain.cli hosted-day
KillSignal=SIGINT
TimeoutStopSec=90
NoNewPrivileges=true
UNIT

# Every minute on weekdays 08:00-15:59 IST. A run already in progress is left alone; a run without today's
# Upstox token exits at once, so the recorder starts within a minute of you clicking Connect Upstox.
sudo tee /etc/systemd/system/tbrain-recorder.timer >/dev/null <<UNIT
[Unit]
Description=Start the Trade Brain recorder on trading days

[Timer]
OnCalendar=Mon..Fri *-*-* 08..15:*:00 Asia/Kolkata
AccuracySec=5s

[Install]
WantedBy=timers.target
UNIT

echo "==> 6/6 HTTPS (Caddy gets and renews a Let's Encrypt certificate for $DOMAIN)"
if [ -f /etc/caddy/Caddyfile ] && ! grep -q "tbrain" /etc/caddy/Caddyfile; then
  sudo cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.orig
fi
sudo tee /etc/caddy/Caddyfile >/dev/null <<CADDY
# tbrain
$DOMAIN {
	encode gzip
	reverse_proxy 127.0.0.1:8765
}
CADDY
sudo systemctl daemon-reload
sudo systemctl enable tbrain-web tbrain-recorder.timer >/dev/null
sudo systemctl enable --now chrony >/dev/null 2>&1 || true

IP_NOW="$(grep '^UPSTOX_STATIC_IP=' "$APP/app.env" 2>/dev/null | cut -d= -f2- || true)"
if [ "$BROKER" = groww ]; then
cat <<NEXT

Done (Groww). Next:
  1. nano $OSD/.env      -> GROWW_API_KEY, GROWW_API_SECRET, GROWW_EXPECTED_UCC (your Groww client code)
  2. nano $APP/app.env   -> owner email (twice), Google client, Upstox app, MongoDB URI
  3. Lightsail/VPS firewall: allow TCP 22, 80, 443 only (NOT 8443). Whitelist this VM's static IP on Groww.
  4. sudo systemctl restart tbrain-orderserver && sudo systemctl restart tbrain-web caddy && sudo systemctl start tbrain-recorder.timer
  5. Open https://$DOMAIN -> sign in -> Connect Upstox -> (after approving today's key on Groww) Connect Groww.
Logs:   journalctl -u tbrain-web -u tbrain-recorder -u tbrain-orderserver -f
Update: cd $REPO && git pull && sudo systemctl restart tbrain-orderserver tbrain-web
        (only with Real money OFF and no open positions; the recorder picks up new code on its next start)
NEXT
else
cat <<NEXT

Done (Upstox). Next:
  1. Upstox developer app (account.upstox.com/developer/apps): redirect URL https://$DOMAIN/upstox/callback,
     and under Static IPs register this VM's static IP: ${IP_NOW:-<your static IP>}
  2. nano $APP/app.env   -> owner email (twice), Google client, Upstox API key/secret, MongoDB URI
     (check UPSTOX_STATIC_IP is the static IP you attached in Lightsail)
  3. Lightsail/VPS firewall: allow TCP 22, 80, 443 only.
  4. sudo systemctl restart tbrain-web caddy && sudo systemctl start tbrain-recorder.timer
  5. Open https://$DOMAIN -> sign in -> Connect Upstox -> Connect Upstox (real-money card) to check orders are allowed.
Logs:   journalctl -u tbrain-web -u tbrain-recorder -f
Update: cd $REPO && git pull && sudo systemctl restart tbrain-web
        (only with Real money OFF and no open positions; the recorder picks up new code on its next start)
NEXT
fi
