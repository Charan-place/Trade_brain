"""Research validation tools. None of this runs live and none of it changes a signal.

  readiness()       which recorded days can actually be replayed (ticks + chain + contract snapshot all present)
  run_baseline()    replay the real engine and N random-entry engines (same gates, stops, exits and costs) over the
                    same days. A rule set has an edge only if it clearly beats the random distribution.
  lookahead_check() replay a day twice, once with the data cut at a time T; calls issued well before T must be
                    identical. Any difference means the engine peeked at data from the future.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import replace
from pathlib import Path

from tbrain.backtest.replay import preset, replay_day
from tbrain.signals.engine import EngineConfig


# ------------------------------------------------------------------ readiness
def readiness(data_dir: Path) -> list[dict]:
    data_dir = Path(data_dir)
    days = sorted({p.name.split("=", 1)[1] for sub in ("ticks", "chain") for p in (data_dir / sub).glob("date=*")})
    out = []
    for day in days:
        n_ticks = len(list((data_dir / "ticks" / f"date={day}").glob("*.parquet")))
        n_chain = len(list((data_dir / "chain" / f"date={day}").glob("*.parquet")))
        has_contracts = (data_dir / "instruments" / f"contracts_{day}.json").exists()
        missing = [name for name, ok in (("ticks", n_ticks), ("chain", n_chain), ("contract snapshot", has_contracts)) if not ok]
        out.append({"day": day, "ticks": n_ticks, "chain": n_chain, "contracts": has_contracts,
                    "replayable": not missing, "missing": missing})
    return out


def format_readiness(rows: list[dict]) -> str:
    if not rows:
        return "no recorded days found"
    lines = [f"{'day':<12}{'tick files':>11}{'chain files':>12}  {'contracts':<10} replay"]
    for r in rows:
        lines.append(f"{r['day']:<12}{r['ticks']:>11}{r['chain']:>12}  {'yes' if r['contracts'] else 'MISSING':<10} "
                     f"{'ok' if r['replayable'] else 'cannot replay (missing ' + ', '.join(r['missing']) + ')'}")
    ok = sum(r["replayable"] for r in rows)
    lines.append(f"\n{ok} of {len(rows)} recorded day(s) can be replayed.")
    return "\n".join(lines)


# ------------------------------------------------------------------ random baseline
def _total(results: list[dict]) -> dict:
    calls = [c for r in results for c in r["calls"]]
    closed = [c for c in calls if c["status"] == "closed" and c["outcome"] != "NO_DATA"]
    return {"calls": len(calls), "closed": len(closed), "wins": sum(c["pnl_per_lot"] > 0 for c in closed),
            "pnl": sum(c["pnl_per_lot"] for c in calls), "sum_r": sum(c["r_now"] for c in closed)}


def run_baseline(data_dir: Path, days: list[str], seeds: int = 20, preset_name: str = "v2.2", prob: float = 0.01,
                 risk_free: float = 0.065, vix_key: str = "NSE_INDEX|India VIX", step_s: float = 1.0,
                 log=print) -> dict:
    """Real rules vs `seeds` random-entry runs on the same days. Costs and slippage are whatever the engine charges."""
    data_dir = Path(data_dir)
    base = preset(preset_name)
    kw = dict(risk_free=risk_free, vix_key=vix_key, step_s=step_s, log=lambda *a: None)
    real = [replay_day(data_dir, d, base, **kw) for d in days]
    log(f"[baseline] real rules ({preset_name}): {_total(real)}")
    rand = []
    for s in range(seeds):
        cfg = replace(base, random_baseline_seed=s, random_baseline_prob=prob)
        rand.append(_total([replay_day(data_dir, d, cfg, **kw) for d in days]))
        log(f"[baseline] random seed {s}: {rand[-1]}")
    return compare(_total(real), rand, days)


def compare(real: dict, rand: list[dict], days: list[str]) -> dict:
    """Where the real result sits inside the random distribution."""
    pn = [r["pnl"] for r in rand]
    mean = sum(pn) / len(pn)
    sd = math.sqrt(sum((x - mean) ** 2 for x in pn) / max(1, len(pn) - 1))
    beat = sum(x < real["pnl"] for x in pn)
    z = (real["pnl"] - mean) / sd if sd else None
    return {"days": days, "real": real, "random_runs": len(rand),
            "random_pnl_mean": mean, "random_pnl_sd": sd, "random_pnl_min": min(pn), "random_pnl_max": max(pn),
            "random_calls_mean": sum(r["calls"] for r in rand) / len(rand),
            "random_r_mean": sum(r["sum_r"] for r in rand) / len(rand),
            "real_beats_share": beat / len(pn), "z": z,
            "verdict": verdict(real["pnl"], mean, sd, beat / len(pn), len(days), real["calls"])}


def verdict(real_pnl: float, mean: float, sd: float, beat_share: float, n_days: int, n_calls: int) -> str:
    if n_calls < 30 or n_days < 5:
        small = f"Only {n_calls} calls over {n_days} day(s): too few to conclude anything. "
    else:
        small = ""
    if beat_share >= 0.95:
        return small + "Real rules beat 95%+ of random entries (still needs more days before it counts as evidence)."
    if beat_share >= 0.80:
        return small + "Real rules are above most random runs but not clearly separated from luck."
    return small + "Real rules are NOT distinguishable from random entries: no evidence the trigger and clues add anything."


def format_baseline(res: dict) -> str:
    r = res["real"]
    return "\n".join([
        f"Days: {', '.join(res['days'])}",
        f"Real rules   : {r['calls']} calls, {r['wins']}/{r['closed']} wins, P&L/lot {r['pnl']:+,.0f}, {r['sum_r']:+.2f}R",
        f"Random entries ({res['random_runs']} runs, same gates, stops, exits, costs):",
        f"   calls/run {res['random_calls_mean']:.1f},  P&L/lot mean {res['random_pnl_mean']:+,.0f} "
        f"(sd {res['random_pnl_sd']:,.0f}, range {res['random_pnl_min']:+,.0f} to {res['random_pnl_max']:+,.0f}), "
        f"mean {res['random_r_mean']:+.2f}R",
        f"Real beat {res['real_beats_share']:.0%} of random runs" + (f"  (z = {res['z']:+.2f})" if res["z"] is not None else ""),
        res["verdict"]])


# ------------------------------------------------------------------ look-ahead check
_HMS = re.compile(r"part-(\d{6})")


def _upto(files: list[Path], hhmmss: int) -> list[Path]:
    keep = []
    for f in files:
        m = _HMS.search(f.name)
        if m and int(m.group(1)) <= hhmmss:
            keep.append(f)
    return keep


def _issued(res: dict, limit_ms: float) -> set:
    return {(c["und"], c["dir"], round(c["issued_ms"] / 1000), round(c["entry"], 2))
            for c in res["calls"] if c["issued_ms"] < limit_ms}


def lookahead_check(data_dir: Path, day: str, cfg: EngineConfig | None = None, cut: str = "12:00",
                    margin_min: int = 3, risk_free: float = 0.065, vix_key: str = "NSE_INDEX|India VIX",
                    step_s: float = 1.0) -> dict:
    """Calls issued before (cut - margin) must be identical whether or not later data exists."""
    from datetime import datetime

    from tbrain.timeutil import IST
    data_dir = Path(data_dir)
    cfg = cfg or EngineConfig()
    hh, mm = (int(x) for x in cut.split(":"))
    tf = sorted((data_dir / "ticks" / f"date={day}").glob("*.parquet"))
    cf = sorted((data_dir / "chain" / f"date={day}").glob("*.parquet"))
    cutoff = hh * 10000 + mm * 100
    kw = dict(risk_free=risk_free, vix_key=vix_key, step_s=step_s, log=lambda *a: None)
    full = replay_day(data_dir, day, cfg, **kw)
    part = replay_day(data_dir, day, cfg, tick_files=_upto(tf, cutoff), chain_files=_upto(cf, cutoff), **kw)
    d = datetime.fromisoformat(day).date()
    limit = datetime.combine(d, datetime.min.time().replace(hour=hh, minute=mm), tzinfo=IST).timestamp() * 1000 - margin_min * 60_000
    a, b = _issued(full, limit), _issued(part, limit)
    return {"day": day, "cut": cut, "calls_before_cut_full": len(a), "calls_before_cut_truncated": len(b),
            "only_in_full": sorted(a - b), "only_in_truncated": sorted(b - a), "ok": a == b}


def format_lookahead(r: dict) -> str:
    if r["ok"]:
        return (f"{r['day']}: PASS. {r['calls_before_cut_full']} call(s) before {r['cut']} are identical with and without "
                f"later data (no look-ahead found).")
    return (f"{r['day']}: FAIL. Calls before {r['cut']} change when later data is removed:\n"
            f"   only with full day: {r['only_in_full']}\n   only with truncated data: {r['only_in_truncated']}")
