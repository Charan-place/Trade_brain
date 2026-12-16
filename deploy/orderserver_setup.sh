#!/usr/bin/env bash
# One-time setup of the Groww order server on a fresh Ubuntu 22.04/24.04 VM with a STATIC public IP
# (e.g. AWS Lightsail Mumbai, $7 plan, static IP attached). Run as the default user:
#
#   git clone <your repo> ~/trade_brain_algorithm && cd ~/trade_brain_algorithm
#   bash deploy/orderserver_setup.sh <STATIC_IP>
#
# Then fill the Groww credentials and client code in ~/tbrain-orderserver/.env
# and run:  sudo systemctl restart tbrain-orderserver
set -euo pipefail
IP="${1:?usage: orderserver_setup.sh <STATIC_PUBLIC_IP|127.0.0.1>}"
BIND=0.0.0.0
if [ "$IP" = 127.0.0.1 ]; then
  BIND=127.0.0.1
fi
REPO="$(cd "$(dirname "$0")/.." && pwd)"
HOME_DIR="$HOME/tbrain-orderserver"
mkdir -p "$HOME_DIR"; chmod 700 "$HOME_DIR"

sudo apt-get update -y
sudo apt-get install -y python3-venv python3-pip openssl

python3 -m venv "$HOME_DIR/venv"
"$HOME_DIR/venv/bin/pip" install -q --upgrade pip
"$HOME_DIR/venv/bin/pip" install -q "$REPO[web]" 'growwapi==1.5.0'

# Self-signed TLS cert for the static IP (the brain pins this exact cert; no CA needed).
if [ ! -f "$HOME_DIR/cert.pem" ]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 825 \
    -keyout "$HOME_DIR/key.pem" -out "$HOME_DIR/cert.pem" \
    -subj "/CN=$IP" -addext "subjectAltName=IP:$IP"
  chmod 600 "$HOME_DIR/key.pem"
fi

if [ ! -f "$HOME_DIR/.env" ]; then
  umask 077
  cat > "$HOME_DIR/.env" <<ENV
GROWW_API_KEY=
GROWW_API_SECRET=
GROWW_EXPECTED_UCC=
# Optional (percent). Stop-limit room below the trigger (0 = one tick). Exits as protected LIMIT orders
# this far under Groww's bid instead of MARKET (set e.g. 3 only if Groww rejects MARKET orders on options).
GROWW_STOP_LIMIT_BUFFER_PCT=0
GROWW_EXIT_LIMIT_BUFFER_PCT=0
TBRAIN_ORDER_SERVER_TOKEN=$(openssl rand -hex 32)
ENV
fi

sudo tee /etc/systemd/system/tbrain-orderserver.service >/dev/null <<UNIT
[Unit]
Description=tbrain Groww order server
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$HOME_DIR
EnvironmentFile=$HOME_DIR/.env
ExecStart=$HOME_DIR/venv/bin/tbrain orderserver --host $BIND --port 8443 --cert $HOME_DIR/cert.pem --key $HOME_DIR/key.pem
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=$HOME_DIR

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable tbrain-orderserver

echo
echo "Done. Next:"
echo "  1. nano $HOME_DIR/.env   -> fill GROWW_API_KEY, GROWW_API_SECRET and GROWW_EXPECTED_UCC (add it on upgrades)"
echo "  2. sudo systemctl restart tbrain-orderserver && sudo systemctl status tbrain-orderserver --no-pager"
if [ "$BIND" = 0.0.0.0 ]; then
  echo "  3. Open TCP 8443 in the Lightsail firewall (Networking tab)."
fi
echo "  4. Copy these into this owner's Trade Brain deployment secrets:"
echo "       TBRAIN_ORDER_SERVER_URL=https://$IP:8443"
echo "       TBRAIN_ORDER_SERVER_TOKEN=<the value in $HOME_DIR/.env>"
echo "       TBRAIN_ORDER_SERVER_CERT=<contents of $HOME_DIR/cert.pem, newlines as \\n>"
echo "     Print the cert on one line with:  awk 'NF{printf \"%s\\\\n\", \$0}' $HOME_DIR/cert.pem"
