"""tbrain CLI:  login | check | instruments | probe | record | report | review | backtest | ui | mongo | web | orderserver"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter

from tbrain.config import Settings
from tbrain.timeutil import ist_date, now_ist


def _token(s: Settings) -> str:
    from tbrain.brokers.upstox.auth import get_token
    return get_token(s)


def cmd_login(s: Settings, a) -> int:
    from tbrain.brokers.upstox.auth import login
    login(s, manual=a.manual, open_browser=not a.no_browser)
    return cmd_check(s, a)


def cmd_check(s: Settings, a) -> int:
    from tbrain.brokers.upstox.auth import load_token, token_is_live
    t = load_token(s)
    if not t:
        print("No token. Run: uv run tbrain login"); return 1
    live = token_is_live(t["access_token"])
    print(f"token obtained {t.get('obtained_at')} -> " + {True: "VALID", False: "EXPIRED/REJECTED (run login)", None: "could not verify (network?)"}[live])
    if s.mongodb_uri:
        print("mongodb: " + _mongo_status(s))
    return 0 if live else 1


def _mongo_status(s: Settings) -> str:
    try:
        from tbrain.storage.mongo import connect, ping
        db = connect(s.mongodb_uri, s.mongodb_db)
        ping(db)
        return f"OK (database '{s.mongodb_db}')"
    except Exception as e:  # noqa: BLE001
        return f"NOT reachable: {type(e).__name__}: {str(e)[:160]}"


def cmd_mongo(s: Settings, a) -> int:
    if not s.mongodb_uri:
        print("MONGODB_URI is not set in .env"); return 1
    from tbrain.storage.mongo import connect, ensure_indexes, import_local, ping
    db = connect(s.mongodb_uri, s.mongodb_db)
    ping(db)
    if a.action == "ping":
        ensure_indexes(db)
        print(f"mongodb OK - database '{s.mongodb_db}', collections: {sorted(db.list_collection_names())}")
        return 0
    import_local(db, s.data_dir, s.owner_email or "local", day=None if a.all else (a.date or ist_date().isoformat()))
    return 0


def cmd_web(s: Settings, a) -> int:
    import uvicorn
    from tbrain.web.app import create_app
    uvicorn.run(create_app(s), host=a.host, port=a.port, log_level="warning")
    return 0


def cmd_orderserver(s: Settings, a) -> int:
    """Static-IP VM only: Groww order server (needs `pip install growwapi` there)."""
    from tbrain.orderserver.main import serve
    return serve(a.host, a.port, a.cert, a.key)


def cmd_instruments(s: Settings, a) -> int:
    from tbrain.brokers.upstox import instruments as ins
    today = ist_date()
    cs = ins.load_contracts(s.instrument_urls, s.underlyings, s.data_dir / "instruments", today, force=a.refresh)
    for und, _seg in s.underlyings:
        mine = [c for c in cs if c.underlying == und]
        exps = ins.option_expiries(cs, und, today)
        fut = ins.nearest_future(cs, und, today)
        lots = Counter(c.lot_size for c in mine if c.kind in ("CE", "PE"))
        print(f"\n{und}: {len(mine)} contracts | index key: {ins.index_key_for(cs, und)}")
        print(f"  nearest future: {fut.trading_symbol if fut else None}")
        print(f"  next option expiries: {[e.isoformat() for e in exps[:4]]}")
        print(f"  lot sizes seen: {dict(lots)}")
    return 0


def cmd_probe(s: Settings, a) -> int:
    from tbrain.collector.recorder import Recorder
    r = Recorder(s, lambda: _token(s), write=False, capture_raw=a.raw, n_strikes=1, n_expiries=1)
    m = r.run(duration_s=a.seconds, respect_hours=False)
    out = s.data_dir / "probe" / f"probe_{now_ist():%Y%m%d_%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    from tbrain.brokers.upstox.normalize import message_type
    types = Counter(message_type(x) for x in r.raw)
    out.write_text(json.dumps({"manifest": m, "raw_types": types, "raw_samples": r.raw}, indent=1, default=str))
    print(f"\nprobe: {m['health']} | raw message types: {dict(types)}\nsaved -> {out}")
    return 0 if m["health"]["rows"] > 0 else 2


def cmd_record(s: Settings, a) -> int:
    from tbrain.collector.recorder import Recorder
    m = Recorder(s, lambda: _token(s), ui_port=None if a.no_ui else a.ui_port,
                 open_browser=not a.no_browser).run(duration_s=a.seconds, respect_hours=not a.now)
    print(json.dumps({k: m[k] for k in ("started", "ended", "subscribed", "health", "rows_written", "chain_rows_written")}, indent=1))
    return 0


def cmd_report(s: Settings, a) -> int:
    import pyarrow.compute as pc
    import pyarrow.dataset as ds
    d = a.date or ist_date().isoformat()
    path = s.data_dir / "ticks" / f"date={d}"
    if not path.exists():
        print(f"no data for {d}"); return 1
    t = ds.dataset(str(path), format="parquet").to_table(columns=["recv_ns", "instrument_key"])
    print(f"{d}: {t.num_rows} rows, {len(pc.unique(t['instrument_key']))} instruments")
    ts = t["recv_ns"].to_numpy()
    ts.sort()
    import numpy as np
    gaps = np.diff(ts) / 1e9
    print(f"span {(ts[-1]-ts[0])/3.6e12:.2f} h | gaps>10s: {(gaps > 10).sum()} | max gap {gaps.max() if len(gaps) else 0:.1f}s")
    vc = pc.value_counts(t["instrument_key"]).to_pylist()
    vc.sort(key=lambda x: -x["counts"])
    for x in vc[: a.top]:
        print(f"  {x['values']:<28} {x['counts']}")
    return 0


def cmd_review(s: Settings, a) -> int:
    from tbrain.signals.review import review
    print(review(s.data_dir / "signals" / "calls.jsonl", None if a.all else (a.date or ist_date().isoformat())))
    return 0


def cmd_backtest(s: Settings, a) -> int:
    from tbrain.backtest.replay import PRESETS, fidelity, format_result, preset, replay_day
    from tbrain.signals.review import load_calls
    names = list(PRESETS) if a.compare else [a.config]
    live = [c for c in load_calls(s.data_dir / "signals" / "calls.jsonl") if c.get("issued_at", "").startswith(a.date)]
    for n in names:
        res = replay_day(s.data_dir, a.date, preset(n), step_s=a.step, risk_free=s.risk_free, vix_key=s.vix_key)
        print(f"\n=== {n} ===\n" + format_result(res))
        if n == "v1" and live:
            print(f"   fidelity vs live session: {fidelity(live, res['calls'])}")
    return 0


def cmd_readiness(s: Settings, a) -> int:
    from tbrain.backtest.validate import format_readiness, readiness
    print(format_readiness(readiness(s.data_dir)))
    if a.restore:
        from tbrain.storage.mongo import connect, restore_contracts
        db = connect(s.mongodb_uri, s.mongodb_db)
        got = restore_contracts(db, s.data_dir)
        print(f"\nrestored {len(got)} contract snapshot(s) from MongoDB: {', '.join(got) or 'none missing'}")
    return 0


def cmd_baseline(s: Settings, a) -> int:
    from tbrain.backtest.validate import format_baseline, readiness, run_baseline
    days = a.days or [r["day"] for r in readiness(s.data_dir) if r["replayable"]]
    if not days:
        print("no replayable days (run `tbrain readiness`)")
        return 1
    res = run_baseline(s.data_dir, days, seeds=a.seeds, preset_name=a.config, prob=a.prob,
                       risk_free=s.risk_free, vix_key=s.vix_key, step_s=a.step,
                       log=(print if a.verbose else (lambda *x: None)))
    print(format_baseline(res))
    return 0


def cmd_lookahead(s: Settings, a) -> int:
    from tbrain.backtest.validate import format_lookahead, lookahead_check, readiness
    days = [a.date] if a.date else [r["day"] for r in readiness(s.data_dir) if r["replayable"]]
    bad = 0
    for d in days:
        r = lookahead_check(s.data_dir, d, cut=a.cut, risk_free=s.risk_free, vix_key=s.vix_key, step_s=a.step)
        print(format_lookahead(r))
        bad += not r["ok"]
    return 1 if bad else 0


def cmd_history(s: Settings, a) -> int:
    from datetime import date
    from tbrain.brokers.upstox import auth
    from tbrain.research.history import pull_index
    token = auth.get_token(s)
    if auth.token_is_live(token) is False:
        print("Upstox token is expired. Run: uv run tbrain login"); return 2
    keys = {"NIFTY": "NSE_INDEX|Nifty 50", "SENSEX": "BSE_INDEX|SENSEX", "VIX": s.vix_key}
    for name, key in keys.items():
        if a.only and a.only != name:
            continue
        r = pull_index(token, name, key, s.data_dir / "history", end=date.today(), start=date.fromisoformat(a.start))
        print(f"{name}: wrote {r['rows_written']:,} candles, {len(r['gaps'])} gap(s)")
    return 0


def cmd_ui(s: Settings, a) -> int:
    from tbrain.ui.server import serve
    serve(s, port=a.port, force_demo=a.demo, open_browser=not a.no_browser)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tbrain", description="Nifty + Sensex options brain (data layer)")
    sub = p.add_subparsers(dest="cmd", required=True)
    x = sub.add_parser("login", help="daily Upstox login (opens browser)")
    x.add_argument("--manual", action="store_true", help="paste redirected URL instead of local listener")
    x.add_argument("--no-browser", action="store_true")
    sub.add_parser("check", help="is today's token valid?")
    x = sub.add_parser("instruments", help="download/inspect NIFTY + SENSEX contracts")
    x.add_argument("--refresh", action="store_true")
    x = sub.add_parser("probe", help="short live test; saves raw decoded samples for schema check")
    x.add_argument("--seconds", type=float, default=20)
    x.add_argument("--raw", type=int, default=12)
    x = sub.add_parser("record", help="record a session (waits for 09:00 IST, stops 15:35 IST)")
    x.add_argument("--now", action="store_true", help="ignore market hours (start immediately)")
    x.add_argument("--seconds", type=float, default=None, help="stop after N seconds")
    x.add_argument("--ui-port", type=int, default=8765, help="embedded brain UI port (push updates every 250 ms)")
    x.add_argument("--no-ui", action="store_true", help="record without the embedded UI")
    x.add_argument("--no-browser", action="store_true", help="don't auto-open the UI")
    x = sub.add_parser("report", help="coverage/gap report for a recorded day")
    x.add_argument("--date", default=None)
    x.add_argument("--top", type=int, default=15)
    x = sub.add_parser("review", help="post-mortem of a day's calls (direction, hour, score, outcome, stop/exit quality)")
    x.add_argument("--date", default=None)
    x.add_argument("--all", action="store_true", help="all recorded days")
    from tbrain.backtest.replay import PRESETS
    x = sub.add_parser("backtest", help=f"replay a recorded day through the real brain + engine ({' / '.join(PRESETS)})")
    x.add_argument("--date", required=True)
    x.add_argument("--config", default="v2.2", choices=list(PRESETS))
    x.add_argument("--compare", action="store_true", help="run all presets")
    x.add_argument("--step", type=float, default=1.0, help="simulated seconds between brain snapshots (live = 0.25)")
    x = sub.add_parser("readiness", help="which recorded days can be replayed (ticks + chain + contract snapshot)")
    x.add_argument("--restore", action="store_true", help="re-create missing contract snapshots from MongoDB")
    x = sub.add_parser("baseline", help="real rules vs random-entry runs on the same days (does the trigger beat luck?)")
    x.add_argument("--days", nargs="*", default=None, help="YYYY-MM-DD ... (default: every replayable day)")
    x.add_argument("--seeds", type=int, default=20)
    x.add_argument("--prob", type=float, default=0.01, help="coin-flip chance per 1-min bar per index")
    x.add_argument("--config", default="v2.2", choices=list(PRESETS))
    x.add_argument("--step", type=float, default=1.0)
    x.add_argument("--verbose", action="store_true")
    x = sub.add_parser("lookahead", help="replay twice (full vs cut at a time); earlier calls must be identical")
    x.add_argument("--date", default=None)
    x.add_argument("--cut", default="12:00")
    x.add_argument("--step", type=float, default=1.0)
    x = sub.add_parser("ui", help="open the brain UI (live while `record` runs; replays the last probe otherwise)")
    x.add_argument("--port", type=int, default=8765)
    x.add_argument("--demo", action="store_true", help="force replay of the latest probe")
    x.add_argument("--no-browser", action="store_true")
    x = sub.add_parser("history", help="research: pull 1-minute index candles (Upstox V3, from Jan 2022) into data/history/")
    x.add_argument("--from", dest="start", default="2022-01-01", help="first day, YYYY-MM-DD (API starts Jan 2022)")
    x.add_argument("--only", choices=["NIFTY", "SENSEX", "VIX"], default=None)
    x = sub.add_parser("mongo", help="MongoDB: ping, or import saved calls/shadows/sessions (idempotent)")
    x.add_argument("action", choices=["ping", "import"])
    x.add_argument("--date", default=None, help="day to import (default today)")
    x.add_argument("--all", action="store_true", help="import every saved day")
    x = sub.add_parser("web", help="hosted-style web app (Google sign-in, Upstox connect, live dashboard)")
    x.add_argument("--host", default="127.0.0.1")
    x.add_argument("--port", type=int, default=8765)
    x = sub.add_parser("orderserver", help="Groww order server for the static-IP VM (HTTPS, signed requests only)")
    x.add_argument("--host", default="0.0.0.0")
    x.add_argument("--port", type=int, default=443)
    x.add_argument("--cert", required=True, help="TLS certificate (PEM)")
    x.add_argument("--key", required=True, help="TLS private key (PEM)")
    a = p.parse_args(argv)
    s = Settings.load()
    try:
        return {"login": cmd_login, "check": cmd_check, "instruments": cmd_instruments, "probe": cmd_probe,
                "record": cmd_record, "report": cmd_report, "ui": cmd_ui, "review": cmd_review, "backtest": cmd_backtest,
                "mongo": cmd_mongo, "web": cmd_web, "orderserver": cmd_orderserver, "history": cmd_history,
                "readiness": cmd_readiness, "baseline": cmd_baseline, "lookahead": cmd_lookahead}[a.cmd](s, a)
    except Exception as e:  # concise errors; no secrets are ever in messages
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
