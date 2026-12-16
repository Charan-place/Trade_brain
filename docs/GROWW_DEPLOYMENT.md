# Deploy Trade Brain with real Groww trading

Each account holder (you, your friend) gets a fully separate deployment: their own dashboard URL, Google login,
Upstox data connection, Groww account, risk settings, database and trade history. Nothing is shared, so one
person's settings, stops or outages never touch the other's money.

Why separate deployments: Groww only accepts orders from a whitelisted **static IPv4**, and the exchange rules allow
one client per IP (family members excepted). Each person should operate their own deployment on their own IP.
[Groww static IP setup](https://groww.in/blog/static-ip-api-trading-setup) ·
[NSE retail algo norms](https://groww.in/blog/nse-issues-new-compliance-norms-for-retail-algo-trading)

How real trading follows paper: every call of the mode selected on the dashboard is traded by the Paper book. When
**Real money** is on and Groww is connected, the same call is also sent to Groww (limit BUY at the ask, capped at the
top of the entry zone), protected by a stop-limit SELL resting at Groww, and closed when the signal closes, at 15:20,
on the daily loss cap, or when you press Exit/Stop. Real can still skip a call that paper takes: price gap > 1 %
between Groww and Upstox, not enough margin, loss cap, max open trades, or no Approve click in 45 s while
`TBRAIN_REAL_CONFIRM_EACH=1`.

---

## Option A (recommended): one Mumbai VM per person

Everything on one machine: dashboard + recorder + Groww order server, HTTPS by Caddy, no Modal.

| | |
|---|---|
| Cost | Lightsail 2 GB (Mumbai, static IPv4 included) $12/month per person, first 3 months free on new accounts. A 1 GB $7 plan may work (2 GB swap is set up); watch memory in a paper session first. |
| Plus | Groww Trading API ₹499/month + GST per account. MongoDB Atlas M0 free. A domain (~₹100–900/year) or a free DuckDNS name. |

### One-time setup (per person)

1. **Groww account**: enable F&O, subscribe to the Trading API, create an API key + secret (approval-type key),
   note your **UCC** (client code, in the Groww profile).
2. **VM**: Lightsail → Create instance → Mumbai (ap-south-1) → Linux, Ubuntu 24.04 → 2 GB plan. Networking →
   attach a **static IP**. Firewall: allow 22, 80, 443 only.
3. **Groww whitelist**: add the VM's static IP on Groww's API page for this account.
4. **Domain**: create an A record (e.g. `trade.yourdomain.com` or `yourname.duckdns.org`) → the static IP.
5. **MongoDB Atlas**: one free M0 cluster in AWS Mumbai can serve both of you: create a separate database
   (`tbrain` for you, `tbrain_friend` for your friend) and a separate database user scoped to it. Network Access:
   add each VM's static IP (no more `0.0.0.0/0`).
6. **Google OAuth client** (Google Cloud Console → APIs & Services → Credentials, Web application): authorized
   redirect URI `https://<domain>/auth/callback`. Consent screen in *Testing* with the owner's Gmail as test user.
   One client can serve both deployments: just add both redirect URIs and both emails.
7. **Upstox developer app** (each person their own Upstox account): redirect URL `https://<domain>/upstox/callback`.
8. **Install** (SSH into the VM):
   ```bash
   git clone <your repo> ~/trade_brain && cd ~/trade_brain
   bash deploy/vm_setup.sh <domain>
   nano ~/tbrain-orderserver/.env      # GROWW_API_KEY, GROWW_API_SECRET, GROWW_EXPECTED_UCC
   nano ~/tbrain-app/app.env           # owner email (twice), Google client, Upstox app, MONGODB_URI, MONGODB_DB
   sudo systemctl restart tbrain-orderserver && sudo systemctl restart tbrain-web caddy
   sudo systemctl start tbrain-recorder.timer
   ```
   Moving **your** existing Modal deployment: keep `MONGODB_DB` the same and copy any `TBRAIN_*` engine settings
   into `app.env` so your history and settings carry over. Reusing Modal's `TBRAIN_ENCRYPTION_KEY` is optional: it
   only protects the daily Upstox token, so with a new key you just connect Upstox again (as every morning). Then stop Modal's
   schedule (`modal app stop trade-brain`) so two recorders never run on the same account.

### Every trading day

1. Before 09:00 open `https://<domain>` → sign in → **Connect Upstox**. The recorder starts within a minute.
2. Approve today's API access on Groww's API Keys page, then click **Connect Groww** on the dashboard. The order
   server checks the client code (UCC) and that F&O is enabled before it accepts the session.
3. Pick the mode, check the loss cap, switch **Real money** on (type the phrase shown).

Logs: `journalctl -u tbrain-web -u tbrain-recorder -u tbrain-orderserver -f`

---

## Option B: keep Modal, add a small order-server VM per person

Use this if your Modal bill stays inside its monthly credit. Per person: a Lightsail 1 GB Mumbai VM ($7/month) running
only the order server, plus the Modal app.

1. Steps 1–3 of Option A, but open TCP **8443** instead of 80/443.
2. On the VM: `bash deploy/orderserver_setup.sh <STATIC_IP>`, fill `~/tbrain-orderserver/.env`, restart.
3. In the Modal secret set `TBRAIN_ORDER_SERVER_URL=https://<STATIC_IP>:8443`, `TBRAIN_ORDER_SERVER_TOKEN` (from the
   VM's `.env`), `TBRAIN_ORDER_SERVER_CERT` (the VM's `cert.pem`, newlines written as `\n`), plus
   `TBRAIN_PRIVATE_OWNER=1` and your email in both `TBRAIN_OWNER_EMAIL` and `TBRAIN_ALLOWED_EMAILS`.
   `modal deploy deploy/modal_app.py`.
4. Friend: create secret `tbrain-secrets-friend` with their values (own Upstox, `MONGODB_DB=tbrain_friend`, own
   session/encryption keys, own order-server URL/token/cert) and deploy with
   `TBRAIN_MODAL_INSTANCE=friend modal deploy deploy/modal_app.py` (PowerShell: `$env:TBRAIN_MODAL_INSTANCE='friend'`,
   then `Remove-Item Env:TBRAIN_MODAL_INSTANCE` before deploying yours again). Atlas network access must stay
   open to Modal (it has no fixed IP).

---

## First live trade: supervised checklist

Start with `TBRAIN_REAL_CONFIRM_EACH=1`, `TBRAIN_REAL_LOTS=1`, `TBRAIN_REAL_MAX_OPEN=1` (the VM template already
does this) and a small loss cap.

1. Run a full day with Real money **off**: data age green, calls and paper trades appear, Groww shows *connected*.
2. Turn Real money on, approve one call. In the Groww app check: the BUY filled, a **SL (stop-limit) SELL** order is
   pending for the same quantity, and the position matches the dashboard.
3. Let it close (or press Exit). Check the stop was cancelled first, then the SELL filled and the position is flat.
4. If Groww **rejects** an order, the reason appears on the trade card and in the logs:
   * Exit rejected as a MARKET order → set `GROWW_EXIT_LIMIT_BUFFER_PCT=3` in `~/tbrain-orderserver/.env` and restart
     the order server. Exits then go as limit orders 3 % under the bid and are re-priced every 8 s until filled.
   * Stop rejected (price too far / LPP) → the bot closes that position and stops real trading for the day. Lower
     `TBRAIN_REAL_SAFETY_STOP_R` (default 2.0 R) and try again on the next session.
5. Only after several clean supervised days, consider `TBRAIN_REAL_CONFIRM_EACH=0` (fully automatic entries).

Notes: Groww blocks SL-M (stop-loss market) for options, so the resting protection is a stop-limit. After a gap it can
stay unfilled; the bot's own exit still sells at market when the signal stops out, and a positions check every 5 s
switches Real money off if Groww and the bot ever disagree. If an order's status is unknown (network drop), the bot
pauses new entries and checks it by its reference; one that Groww never received is given up after 60 s.
[Groww F&O order rules](https://groww.in/help/stocks%2C-f%26o%2C-ipo-%26-mtf/sx-fno/why-is-my-f-o-order-getting-rejected--53)

The repo's [research results](RESEARCH_RESULTS.md) have not yet shown a profitable strategy; check the
[paper gate](RESEARCH_PREREGISTRATION.md) against your own paper results before trading size.

## Frontend

The dashboard HTML is served by the Python app on the same origin as the Google session cookie, the live WebSocket,
the Upstox/Google callbacks and the real-money controls. Hosting the HTML on Vercel would need cross-site cookies and
CORS on every endpoint and saves nothing, because the backend VM has to run anyway. Keep it on the VM.
