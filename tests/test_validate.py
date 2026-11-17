"""Research-validation tooling: random baseline, readiness report, contract-snapshot backup, look-ahead helpers."""
import json
from dataclasses import replace

import pytest

from tbrain.backtest import validate as V
from tbrain.signals.engine import EngineConfig, SignalEngine
from tests.test_signals import NOW_MS, _ctx, _tracker


def _flat_ctx():
    """A day where the normal engine sees NO breakout (last candle does not close above the 10-min high)."""
    ctx = _ctx()
    ctx["bars"] = [list(b) for b in ctx["bars"]]
    last = ctx["bars"][-1]
    last[4] = ctx["bars"][-2][4] - 1          # close back inside the range
    last[2] = min(last[2], ctx["bars"][-2][2])
    return ctx


def _issues(cfg, ctx):
    eng = SignalEngine(cfg, store_dir=None, log=lambda *a: None)
    blk = eng.step(NOW_MS, {"NIFTY": ctx}, _tracker())
    return blk["calls"], blk["diagnostics"]["NIFTY"]


def test_normal_engine_issues_nothing_without_a_breakout_but_baseline_enters_anyway():
    calls, d = _issues(EngineConfig(), _flat_ctx())
    assert calls == [] and not d["sides"]["bullish"]["trigger"] and not d["sides"]["bearish"]["trigger"]
    calls, d = _issues(EngineConfig(random_baseline_seed=1, random_baseline_prob=1.0, min_rr_net=0.0), _flat_ctx())
    assert len(calls) == 1 and "random baseline" in (calls[0]["trigger"] or "")


def test_baseline_probability_zero_never_fires_and_same_seed_gives_same_draw():
    assert _issues(EngineConfig(random_baseline_seed=3, random_baseline_prob=0.0), _flat_ctx())[0] == []
    a = _issues(EngineConfig(random_baseline_seed=7, random_baseline_prob=1.0, min_rr_net=0.0), _flat_ctx())[0]
    b = _issues(EngineConfig(random_baseline_seed=7, random_baseline_prob=1.0, min_rr_net=0.0), _flat_ctx())[0]
    assert [c["direction"] for c in a] == [c["direction"] for c in b]
    dirs = {_issues(EngineConfig(random_baseline_seed=s, random_baseline_prob=1.0, min_rr_net=0.0), _flat_ctx())[0][0]["direction"]
            for s in range(30)}
    assert len(dirs) == 2                                    # both directions get drawn across seeds


def test_baseline_keeps_every_other_gate():
    cfg = EngineConfig(random_baseline_seed=1, random_baseline_prob=1.0, min_rr_net=0.0)
    calls, d = _issues(cfg, dict(_flat_ctx(), feed_age=99.0))        # stale feed must still block
    assert calls == [] and any("feed stale" in g for g in d["gates"])
    calls, d = _issues(replace(cfg, min_rr_net=1.5), _flat_ctx())     # so must the net reward:risk gate
    assert calls == [] and "net R:R" in (d["blocked"] or "")


def test_default_config_has_no_baseline():
    assert EngineConfig().random_baseline_seed is None


def test_compare_and_verdict():
    real = {"calls": 40, "closed": 40, "wins": 18, "pnl": 1000.0, "sum_r": 2.0}
    rand = [{"calls": 40, "closed": 40, "wins": 17, "pnl": p, "sum_r": 0.0} for p in (-3000, -2000, -1000, 0, 500, 1500)]
    r = V.compare(real, rand, ["d%d" % i for i in range(6)])
    assert r["real_beats_share"] == pytest.approx(5 / 6) and r["verdict"].startswith("Real rules are above most")
    low = V.compare(dict(real, pnl=-4000.0), rand, ["a"])
    assert "NOT distinguishable" in low["verdict"] and "too few" in low["verdict"]
    assert "beat 95%" in V.verdict(9999, 0, 100, 1.0, 10, 100)
    assert "too few" not in V.verdict(9999, 0, 100, 1.0, 10, 100)


def test_readiness_reports_missing_pieces(tmp_path):
    for sub, day in (("ticks", "2026-10-19"), ("chain", "2026-10-19"), ("ticks", "2026-10-21"), ("chain", "2026-10-21")):
        d = tmp_path / sub / f"date={day}"
        d.mkdir(parents=True)
        (d / "part-092510-1-00001.parquet").write_bytes(b"x")
    (tmp_path / "instruments").mkdir()
    (tmp_path / "instruments" / "contracts_2026-10-19.json").write_text("[]")
    rows = {r["day"]: r for r in V.readiness(tmp_path)}
    assert rows["2026-10-19"]["replayable"] and not rows["2026-10-21"]["replayable"]
    assert rows["2026-10-21"]["missing"] == ["contract snapshot"]
    txt = V.format_readiness(list(rows.values()))
    assert "MISSING" in txt and "1 of 2" in txt
    assert V.format_readiness([]) == "no recorded days found"


def test_file_cut_and_issue_key_helpers(tmp_path):
    from pathlib import Path
    fs = [Path(f"part-{t}-9-0000{i}.parquet") for i, t in enumerate(("092510", "115959", "120000", "120030"), 1)]
    assert [f.name[5:11] for f in V._upto(fs, 120000)] == ["092510", "115959", "120000"]
    res = {"calls": [{"und": "NIFTY", "dir": 1, "issued_ms": 1000.0, "entry": 100.004},
                     {"und": "NIFTY", "dir": -1, "issued_ms": 9_000_000.0, "entry": 90.0}]}
    assert V._issued(res, 5000) == {("NIFTY", 1, 1, 100.0)}
    r = {"ok": False, "day": "d", "cut": "12:00", "only_in_full": [1], "only_in_truncated": []}
    assert "FAIL" in V.format_lookahead(r) and "PASS" in V.format_lookahead(dict(r, ok=True, calls_before_cut_full=3))


def test_contract_snapshot_backup_and_restore_roundtrip(tmp_path):
    mongomock = pytest.importorskip("mongomock")
    from tbrain.storage.mongo import MongoSink, restore_contracts
    db = mongomock.MongoClient()["t"]
    sink = MongoSink(db, owner="o@x.com", log=lambda *a: None)
    text = json.dumps([{"instrument_key": "NSE_FO|1", "n": i} for i in range(500)])
    assert sink.archive_contracts("2026-11-17", text) is True
    assert sink.archive_contracts("2026-11-17", text) is True                 # idempotent
    assert db.contract_snapshots.count_documents({}) == 1
    assert db.contract_snapshots.find_one({"_id": "2026-11-17"})["bytes"] == len(text)
    assert restore_contracts(db, tmp_path) == ["2026-11-17"]
    assert (tmp_path / "instruments" / "contracts_2026-11-17.json").read_text() == text
    assert restore_contracts(db, tmp_path) == []                              # never overwrites an existing file
    sink.close()
