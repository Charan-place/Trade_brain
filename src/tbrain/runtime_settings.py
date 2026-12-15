"""Dashboard switches the brain picks up while running (no restart, no redeploy).

Only whitelisted booleans are stored (see SignalEngine.RUNTIME_KEYS):
  allow_afternoon     - keep issuing calls after the 12:00 cutoff (default off)
  dd_stop             - drawdown stop on today's closed calls (default on)
  t1_direction_check  - at T1, exit now instead of riding if trend/VWAP or last 2 candles flip (default off)
  vol_regime_filter   - tighten SL + raise the score bar when local ATR is spiking vs the day's trailing median ATR (default off)
  regime_gate         - breakout calls only once 'trend' regime is confirmed for regime_confirm_bars bars (default off)
  event_calendar_gate - block new calls around known scheduled events (RBI MPC/Budget/FOMC reaction) (default off)
Local:  data/live/settings.json.   Modal: the shared modal.Dict (key "settings").
"""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime
from pathlib import Path

from tbrain.timeutil import IST

ALLOWED = ("allow_afternoon", "dd_stop", "t1_direction_check", "vol_regime_filter", "regime_gate",
           "event_calendar_gate")
MODES = ("conservative", "balanced", "aggressive", "custom")


def clean(d: dict | None) -> dict:
    out = {k: v for k, v in (d or {}).items() if k in ALLOWED and isinstance(v, bool)}
    mode = (d or {}).get("mode")
    if mode in MODES:
        out["mode"] = mode
    return out


def _today() -> str:
    return datetime.now(IST).date().isoformat()


class _Store:
    """Shared doc: dashboard switches (whitelisted booleans) + owner-only real-money control + a command queue.
    Subclasses implement _load() / _save(doc)."""

    def _load(self) -> dict:  # pragma: no cover - overridden
        raise NotImplementedError

    def _save(self, doc: dict) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def get(self) -> dict:
        return clean(self._load())

    def update(self, changes: dict) -> dict:
        doc = self._load()
        update = clean(changes)
        if any(k in changes for k in ALLOWED) and "mode" not in update:
            update["mode"] = "custom"
        doc.update(update)
        self._save(doc)
        return clean(doc)

    # ---- hard stop: kept apart from the settings doc so that no other write can overwrite it. There is no "clear".
    def _load_halt(self) -> dict:  # pragma: no cover - overridden
        raise NotImplementedError

    def _save_halt(self, doc: dict) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def halted(self, day: str | None = None) -> str | None:
        """Why real trading is stopped for `day` (default: today, IST), or None. Raises if it cannot be read."""
        h = self._load_halt()
        return (h.get("why") or "stopped for today") if h.get("day") == (day or _today()) else None

    def halt_today(self, why: str, day: str | None = None) -> str:
        """Stop real trading until the next day. The first reason given for a day is kept."""
        day = day or _today()
        first = self.halted(day)
        if first is None:
            self._save_halt({"day": day, "why": str(why)[:200], "ms": time.time() * 1000})
        why = first or str(why)[:200]
        self.set_real(on=False, why_off=why)
        return why

    # ---- real money (owner only; validated by the web layer before it gets here)
    def get_real(self) -> dict:
        r = self._load().get("_real") or {}
        return {"on": bool(r.get("on")), "loss_cap": r.get("loss_cap"), "changed_ms": r.get("changed_ms"),
                "why_off": r.get("why_off")}

    def set_real(self, **fields) -> dict:
        doc = self._load()
        r = dict(doc.get("_real") or {})
        r.update({k: v for k, v in fields.items() if k in ("on", "loss_cap", "why_off")})
        r["changed_ms"] = time.time() * 1000
        doc["_real"] = r
        self._save(doc)
        return self.get_real()

    # ---- commands (exit one / exit all / approve), processed once each by the execution hub
    def push_command(self, kind: str, call_id: str | None = None) -> dict:
        doc = self._load()
        cmds = [c for c in (doc.get("_cmds") or []) if time.time() * 1000 - c.get("ms", 0) < 3_600_000][-50:]
        c = {"id": uuid.uuid4().hex[:12], "kind": kind, "call_id": call_id, "ms": time.time() * 1000}
        cmds.append(c)
        doc["_cmds"] = cmds
        self._save(doc)
        return c

    def commands(self) -> list[dict]:
        return list(self._load().get("_cmds") or [])


class FileSettings(_Store):
    def __init__(self, path: Path):
        self.path = Path(path)

    def _load_halt(self) -> dict:
        try:
            d = json.loads(self.path.with_name("halt.json").read_text())
        except FileNotFoundError:
            return {}
        return d if isinstance(d, dict) else {}   # an unreadable file raises: callers then refuse new entries

    def _save_halt(self, doc: dict) -> None:
        f = self.path.with_name("halt.json")
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc))
        os.replace(tmp, f)

    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self, doc: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc))
        os.replace(tmp, self.path)


class DictSettings(_Store):
    def __init__(self, d, key: str = "settings"):
        self.d, self.key = d, key

    def _load_halt(self) -> dict:
        d = self.d.get(self.key + "_halt")      # errors propagate: callers then refuse new entries
        return dict(d) if isinstance(d, dict) else {}

    def _save_halt(self, doc: dict) -> None:
        self.d[self.key + "_halt"] = doc

    def _load(self) -> dict:
        try:
            d = self.d.get(self.key)
            return dict(d) if isinstance(d, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _save(self, doc: dict) -> None:
        self.d[self.key] = doc
