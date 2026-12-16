"""Where the web app gets the brain's live state.

Local:  FileStateSource reads data/live/state.json (the recorder rewrites it every few seconds).
Modal:  the recorder publishes a zlib-compressed snapshot into a modal.Dict about once a second
        (make_dict_publisher); the web container reads it with DictStateSource.
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
import time
import zlib
from pathlib import Path

STALE_S = 30


def encode(snap: dict) -> dict:
    return {"ts": time.time(), "z": zlib.compress(json.dumps(snap, default=str, separators=(",", ":")).encode(), 6)}


def decode(rec: dict | None) -> dict | None:
    if not rec or "z" not in rec:
        return None
    st = json.loads(zlib.decompress(rec["z"]))
    age = time.time() - float(rec.get("ts") or 0)
    if age > STALE_S:
        st["mode"] = "stale"
        st.setdefault("feed", {})["note"] = f"Brain not running right now; showing the state from {age / 60:.0f} min ago"
    return st


EMPTY = {"mode": "empty", "underlyings": {}, "brain": [],
         "feed": {"note": "No live data yet - the brain starts at 09:00 IST on trading days once Upstox is connected"},
         "signals": {"status": "observing", "calls": [], "reason": "No data yet", "scoreboard": {"calls": 0}}}


class FileStateSource:
    def __init__(self, settings):
        self.s = settings

    def latest(self) -> dict:
        from tbrain.ui.server import current_state
        return current_state(self.s)


class DictStateSource:
    def __init__(self, d, key: str = "state"):
        self.d, self.key = d, key

    def latest(self) -> dict:
        try:
            return decode(self.d.get(self.key)) or EMPTY
        except Exception:  # noqa: BLE001 - a read hiccup should show 'empty', not a 500
            return EMPTY


def _to_json(v):
    if isinstance(v, (bytes, bytearray)):
        return {"__b64__": base64.b64encode(bytes(v)).decode()}
    if isinstance(v, dict):
        return {k: _to_json(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_to_json(x) for x in v]
    return v


def _from_json(v):
    if isinstance(v, dict):
        if set(v) == {"__b64__"}:
            return base64.b64decode(v["__b64__"])
        return {k: _from_json(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_from_json(x) for x in v]
    return v


class LocalState:
    """Dict-like store shared by the web app and the recorder on ONE machine (the single-VM deployment).

    One file per key, replaced atomically, so a reader never sees half a write. Same interface as the Modal Dict
    (get / item assignment), so DictStateSource, make_dict_publisher and DictSettings work unchanged. Keeps the
    once-a-second brain snapshot on local disk instead of sending it to a database."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass

    def _path(self, key: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in key)
        return self.root / f"{safe}.json"

    def get(self, key: str, default=None):
        try:
            with self._path(key).open(encoding="utf-8") as f:
                return _from_json(json.load(f))
        except FileNotFoundError:
            return default

    def __setitem__(self, key: str, value) -> None:
        path = self._path(key)
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=f".{path.stem}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(_to_json(value), f, separators=(",", ":"), default=str)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


class MongoState:
    """Shared recorder snapshots and dashboard controls when the web app and recorder run on different machines."""

    def __init__(self, db, owner_email: str):
        self.collection = db["hosted_state"]
        self.owner_email = owner_email

    def get(self, key: str):
        row = self.collection.find_one({"_id": f"{self.owner_email}:{key}"}, {"value": 1})
        return row["value"] if row is not None else None

    def __setitem__(self, key: str, value: dict) -> None:
        self.collection.update_one({"_id": f"{self.owner_email}:{key}"}, {"$set": {"value": value}}, upsert=True)


def make_dict_publisher(d, key: str = "state", every_s: float = 1.0, log=print):
    """Return a cheap snap -> None hook for Recorder(publish=...). Throttled; never raises."""
    last = [0.0]
    warned = [0.0]

    def publish(snap: dict) -> None:
        now = time.monotonic()
        if now - last[0] < every_s:
            return
        last[0] = now
        try:
            d[key] = encode(snap)
        except Exception as e:  # noqa: BLE001
            if time.time() - warned[0] > 60:
                warned[0] = time.time()
                log(f"[publish] state not shared with the web app: {e!r}")

    return publish
