"""Trade Brain on Modal (https://modal.com) - compares strategy modes; owner-only optional broker execution.

Deploy:   modal deploy deploy/modal_app.py
Run now:  modal run deploy/modal_app.py::record_day        (manual start, e.g. after a crash)
Logs:     Modal dashboard -> Apps -> trade-brain

Pieces
- web          FastAPI app: Google sign-in, "Connect Upstox" (daily), live dashboard. Stable *.modal.run URL.
- record_day   the brain for one trading day (09:00-15:35 IST). Started right after you connect Upstox, and by
               a 09:00 IST weekday schedule as a fallback. Exits at once if Upstox isn't connected today or if
               another recorder is already running.
- Storage      Modal Volume "tbrain-data" -> raw ticks/chain (Parquet), calls/shadows (jsonl), sessions.
               MongoDB Atlas -> calls, shadows, minute features, daily summaries, users, encrypted Upstox tokens.
               Modal Dict "tbrain-state" -> the latest brain snapshot for the dashboard.
- Secrets      Modal secret "tbrain-secrets" (see README "Deploy on Modal").
"""
import os
import re
from pathlib import Path

import modal

ROOT = Path(__file__).resolve().parents[1]
REGION = "ap-south"          # Mumbai: close to Upstox. Region pricing multiplier applies (see Modal pricing).
INSTANCE = os.environ.get("TBRAIN_MODAL_INSTANCE", "")
if INSTANCE and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}", INSTANCE):
    raise ValueError("TBRAIN_MODAL_INSTANCE must be 1–24 lowercase letters, digits or hyphens")
SUFFIX = f"-{INSTANCE}" if INSTANCE else ""

app = modal.App(f"trade-brain{SUFFIX}")

image = (
    modal.Image.debian_slim(python_version="3.12")
    .uv_pip_install(requirements=[str(ROOT / "deploy" / "requirements.txt")])   # pinned: uv export of uv.lock
    .env({"TBRAIN_DATA_DIR": "/data", "TBRAIN_SECRETS_DIR": "/data/.secrets", "TBRAIN_FLUSH_S": "60",
          "PYTHONPATH": "/root/src", "TZ": "Asia/Kolkata"})
    .add_local_dir(ROOT / "src", remote_path="/root/src", ignore=["**/__pycache__/**"])
)

secrets = [modal.Secret.from_name(f"tbrain-secrets{SUFFIX}")]
data = modal.Volume.from_name(f"tbrain-data{SUFFIX}", create_if_missing=True, version=2)
state = modal.Dict.from_name(f"tbrain-state{SUFFIX}", create_if_missing=True)


def load_settings(instance: str):
    from tbrain.config import Settings

    settings = Settings.load()
    if instance:
        settings.require_private_owner()
        if settings.mongodb_db == "tbrain":
            raise RuntimeError("Set MONGODB_DB to a dedicated database for this Modal instance")
    return settings


@app.function(image=image, secrets=secrets, volumes={"/data": data}, region=REGION,
              cpu=1.0, memory=2048, timeout=8 * 3600,
              schedule=modal.Cron("0 9 * * 1-5", timezone="Asia/Kolkata"))
def record_day() -> str:
    from tbrain.web.hosted import run_hosted_day
    why = run_hosted_day(load_settings(INSTANCE), state, log=lambda *a: print(*a, flush=True))
    print(f"[hosted] record_day finished: {why}", flush=True)
    data.commit()
    return why


@app.function(image=image, secrets=secrets, region=REGION, scaledown_window=300)
@modal.concurrent(max_inputs=50)
@modal.asgi_app()
def web():
    from tbrain.web.app import create_app
    from tbrain.web.state import DictStateSource

    s = load_settings(INSTANCE)

    def start_today(email: str) -> None:
        if email == s.owner_email:
            record_day.spawn()

    from tbrain.runtime_settings import DictSettings
    return create_app(s, state_source=DictStateSource(state), on_upstox_connected=start_today,
                      settings_store=DictSettings(state))
