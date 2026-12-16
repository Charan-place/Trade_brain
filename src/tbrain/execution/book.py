"""TradeBook: one book (paper or real) following each call from entry to exit.

States:  approval -> entry -> open -> exiting -> closed      (or: skipped / missed / closed early)
  approval  real only, confirm-each mode: waiting for the owner to tap Approve (expires)
  entry     LIMIT BUY working at the ask, capped at the top of the call's entry zone; never chases
  open      filled; a protective SL_M SELL rests at the broker (safety stop, default -2R on premium)
  exiting   exit requested (signal close, manual Exit, loss cap, switch off, 15:20): cancel the stop FIRST,
            then sell what is still held - so we can never sell twice or go short
Invariants (tested): never sell more than held; one exit sequence at a time; every filled position has a stop.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from tbrain.execution.broker import CANCELLED, DONE, FILLED, OPEN, REJECTED, BrokerError, OrderSubmissionUnknown, tick_down, tick_up
from tbrain.signals.engine import real_cost_per_lot
from tbrain.timeutil import IST

ACTIVE = ("approval", "entry", "open", "exiting")
STOP_ATTEMPTS = 3
# Real only. An order whose submission was not confirmed and that the broker still does not know by its reference
# this long after it was sent never reached the broker: give up on it (entry) or send it again under the same reference (sell).
UNCONFIRMED_GIVE_UP_MS = 60_000
EXIT_REPRICE_MS = 8_000          # an exit order still working after this long is cancelled and sent again at a fresh price
EXIT_REJECT_BACKOFF_MS = 10_000  # wait between exit attempts after the broker rejected one
EXIT_REJECT_ALERT = 3            # this many rejected exits in a row stops real trading for the day (with an alert)


@dataclass
class BookConfig:
    lots: int = 1
    max_open: int = 2
    max_orders: int = 20
    entry_timeout_s: float = 20.0
    approval_timeout_s: float = 45.0
    safety_stop_r: float = 2.0           # broker-side stop distance in R (premium); exits normally follow the signal
    cost_per_lot_inr: float = 40.0
    confirm_each: bool = False
    real_costs: bool = False             # True: P&L uses the actual charge schedule instead of the flat figure


class TradeBook:
    def __init__(self, name: str, broker, cfg: BookConfig | None = None, log=print, store_dir: Path | None = None,
                 on_event=None, now_fn=None, quote_fn=None, persist_intent=None):
        self.name, self.broker, self.cfg, self.log = name, broker, cfg or BookConfig(), log
        self.quote_fn = quote_fn          # where live prices come from (real: the brain's own feed, never a network call)
        self.now_fn = now_fn or (lambda: time.time() * 1000)
        self.trades: dict[str, dict] = {}
        self.orders_today = 0
        self.store = (Path(store_dir) / f"{name}.jsonl") if store_dir else None
        self.on_event = on_event
        self.persist_intent = persist_intent
        self.errors = 0
        self.stop_failed: str | None = None   # set when a filled position could not be protected
        # Real broker orders outlive the recorder process and must be resumed. PaperBroker's
        # in-memory orders do not, so restoring its journal would leave dangling IDs (e.g. P1).
        if self.name == "real":
            self._restore_journal()

    def _restore_journal(self) -> None:
        """Restore the latest per-trade snapshots so a recorder restart can manage existing broker orders."""
        if not self.store or not self.store.exists():
            return
        try:
            with self.store.open() as f:
                for line in f:
                    try:
                        row = json.loads(line)
                        trade = row.get("trade")
                        if isinstance(trade, dict):
                            self.restore_trade(trade)
                    except (json.JSONDecodeError, TypeError):
                        continue
        except OSError as e:
            self.log(f"[{self.name}] execution journal restore failed: {e}")
        self._recount_orders_today()

    def restore_trade(self, trade: dict, event_names=None) -> None:
        """Merge a durable trade snapshot; newer journal/Mongo state wins."""
        if not isinstance(trade, dict) or trade.get("book") != self.name or not trade.get("id"):
            return
        today = datetime.fromtimestamp(self.now_fn() / 1000, IST).date()
        created = datetime.fromtimestamp(float(trade.get("created_ms") or 0) / 1000, IST).date()
        if trade.get("state") not in ACTIVE and created != today:
            return
        old = self.trades.get(trade["id"])
        if old and float(old.get("updated_ms") or 0) > float(trade.get("updated_ms") or 0):
            return
        self.trades[trade["id"]] = dict(trade)
        self._recount_orders_today()

    def _recount_orders_today(self) -> None:
        today = datetime.fromtimestamp(self.now_fn() / 1000, IST).date()
        count = 0
        for trade in self.trades.values():
            for event in trade.get("events") or ():
                ms = event.get("ms") or 0
                if ms and datetime.fromtimestamp(ms / 1000, IST).date() == today and event.get("event") in (
                        "entry_sent", "stop_placed", "exit_sent"):
                    count += 1
        self.orders_today = max(self.orders_today, count)

    # ------------------------------------------------------------------ helpers
    def _rec(self, t: dict, event: str, **extra) -> None:
        now = self.now_fn()
        t["updated_ms"] = now
        t.setdefault("events", []).append({"event": event, "ms": now, **extra})
        if self.store:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            with self.store.open("a") as f:
                f.write(json.dumps({"event": event, "ms": now, "trade": t}, default=str) + "\n")
        if self.on_event:
            try:
                self.on_event(self.name, event, t)
            except Exception:  # noqa: BLE001
                pass

    def open_trades(self) -> list[dict]:
        return [t for t in self.trades.values() if t["state"] in ACTIVE]

    def held(self, t: dict) -> int:
        return max(0, t["filled_qty"] - t["exit_qty"])

    def _call_quote(self, t: dict) -> dict:
        if self.quote_fn is not None:
            return self.quote_fn(t["instrument"]) or {}
        return self.broker.quote(t["instrument"]) or {}

    def realized_pnl(self) -> float:
        return sum(t["pnl"] for t in self.trades.values() if t["state"] == "closed" and t.get("pnl") is not None)

    def unrealized_pnl(self) -> float:
        tot = 0.0
        for t in self.open_trades():
            h = self.held(t)
            bid = (self._call_quote(t) or {}).get("bp1")
            if h and bid and t.get("entry_price"):
                tot += (bid - t["entry_price"]) * h
        return tot

    # ------------------------------------------------------------------ signal hooks
    def on_issue(self, call: dict, gate=None, now_ms: float | None = None) -> dict:
        tid = f"{self.name}:{call['id']}"
        if tid in self.trades:
            return self.trades[tid]
        lots = max(1, int(self.cfg.lots))
        t = {"id": tid, "book": self.name, "call_id": call["id"], "mode": call.get("mode", "balanced"),
             "und": call.get("und"), "symbol": call.get("symbol"),
             "instrument": call["instrument_key"], "lot_size": int(call.get("lot") or 1), "lots": lots,
             "qty": lots * int(call.get("lot") or 1), "zone": call.get("entry_zone"), "signal_entry": call.get("entry"),
             "p_sl": call.get("p_sl"), "dir": call.get("dir"), "state": "skipped", "reason": None, "filled_qty": 0, "exit_qty": 0,
             "exit_value": 0.0, "entry_price": None, "exit_price": None, "pnl": None, "entry_order": None,
             "stop_order": None, "exit_orders": [], "created_ms": now_ms or self.now_fn(), "closed_ms": None,
             "exit_reason": None, "approval_expires_ms": None}
        self.trades[tid] = t
        if len(self.open_trades()) >= self.cfg.max_open:
            t["reason"] = f"max {self.cfg.max_open} open positions"
        elif self.orders_today >= self.cfg.max_orders:
            t["reason"] = f"max {self.cfg.max_orders} orders today"
        elif gate is not None:
            ok, why = gate(t, call)
            if not ok:
                t["reason"] = why
        if t["reason"]:
            self._rec(t, "skipped", reason=t["reason"])
            return t
        if self.cfg.confirm_each:
            t["state"] = "approval"
            t["approval_expires_ms"] = t["created_ms"] + self.cfg.approval_timeout_s * 1000
            self._rec(t, "awaiting_approval")
            return t
        self._enter(t)
        return t

    def approve(self, call_id: str) -> dict | None:
        t = self.trades.get(f"{self.name}:{call_id}")
        if t and t["state"] == "approval":
            self._rec(t, "approved")
            self._enter(t)
        return t

    def on_t1(self, call: dict) -> None:
        t = self.trades.get(f"{self.name}:{call['id']}")
        if not t or t["state"] != "open" or not t.get("stop_order") or not t.get("entry_price"):
            return
        # Once T1 is reached, protect the filled position at its actual average fill price.
        # The call's modelled p_sl is below entry and would leave the broker stop at a loss.
        new = tick_down(t["entry_price"])
        try:
            o = self.broker.get(t["stop_order"])
            if o.status == OPEN and (o.trigger or 0) < new:
                self.broker.modify(o.id, trigger=new)
                self._rec(t, "stop_raised", trigger=new)
        except BrokerError as e:
            self._err(t, e)

    def on_close(self, call: dict, reason: str | None = None) -> None:
        t = self.trades.get(f"{self.name}:{call['id']}")
        if t:
            self.exit(t["id"], reason or f"signal {call.get('outcome') or 'close'}")

    # ------------------------------------------------------------------ actions
    def _enter(self, t: dict) -> None:
        q = self._call_quote(t)
        ask = q.get("ap1")
        hi = (t["zone"] or [None, None])[1] or t["signal_entry"]
        limit = tick_up(min(ask, hi) if ask and hi else (ask or hi))
        if self.name == "real" and hasattr(self.broker, "lookup"):
            # Persist the intent before sending any real BUY. A restart can recover it by reference.
            t.update(state="entry", entry_limit=limit, entry_pending=True, entry_submit_ms=self.now_fn())
            self._rec(t, "entry_submitting", limit=limit)
        try:
            if t.get("entry_pending") and self.persist_intent:
                try:
                    self.persist_intent(t)
                except Exception as e:  # noqa: BLE001
                    raise BrokerError(f"could not save the real entry before submission: {type(e).__name__}") from e
            o = self.broker.place(ref=f"{t['id']}:E", instrument=t["instrument"], side="BUY", qty=t["qty"],
                                  kind="LIMIT", price=limit)
        except OrderSubmissionUnknown as e:
            if t.get("entry_pending"):
                self._err(t, e)
                self._rec(t, "entry_unconfirmed")
                return
            raise
        except BrokerError as e:
            if t.get("entry_pending"):
                t["entry_pending"] = False
            t["state"], t["reason"] = "skipped", f"broker error: {e}"
            self._rec(t, "skipped", reason=t["reason"])
            return
        t["state"] = "entry"
        self._record_entry(t, o, limit)
        if o.status == REJECTED:
            t["state"], t["reason"] = "skipped", f"entry rejected: {o.reason}"
            self._rec(t, "skipped", reason=t["reason"])
        else:
            self._sync(t)

    def _record_entry(self, t: dict, o, limit: float) -> None:
        if t.get("entry_pending"):
            t["entry_pending"] = False
        self.orders_today += 1
        t["entry_order"], t["entry_limit"] = o.id, limit
        self._rec(t, "entry_sent", limit=limit, order=o.to_json())

    def exit(self, trade_id: str, reason: str) -> dict | None:
        t = self.trades.get(trade_id)
        if not t or t["state"] not in ACTIVE:
            return t
        t["exit_reason"] = t.get("exit_reason") or reason
        if t["state"] == "approval":
            t["state"], t["reason"] = "skipped", f"not approved ({reason})"
            self._rec(t, "skipped", reason=t["reason"])
            return t
        if t["state"] == "entry" and t["entry_order"]:
            try:
                self.broker.cancel(t["entry_order"])
            except BrokerError as e:
                self._err(t, e)
        t["state"] = "exiting"
        self._rec(t, "exit_requested", reason=reason)
        self._sync(t)
        return t

    def exit_all(self, reason: str) -> None:
        for t in self.open_trades():
            self.exit(t["id"], reason)

    # ------------------------------------------------------------------ the loop
    def tick(self, now_ms: float | None = None) -> None:
        now_ms = now_ms or self.now_fn()
        for t in self.open_trades():
            if t["state"] == "approval" and now_ms >= (t["approval_expires_ms"] or 0):
                t["state"], t["reason"] = "skipped", "approval timed out"
                self._rec(t, "skipped", reason=t["reason"])
                continue
            if t["state"] == "entry" and now_ms - t["created_ms"] >= self.cfg.entry_timeout_s * 1000:
                self._sync(t)
                if t["state"] == "entry" and t["entry_order"]:
                    try:
                        self.broker.cancel(t["entry_order"])
                    except BrokerError as e:
                        self._err(t, e)
                        continue
                    self._sync(t)
                    if self.name == "paper" and t["state"] == "entry" and t["filled_qty"] == 0:
                        t["state"], t["reason"] = "missed", "entry not filled in time (no chasing)"
                        self._rec(t, "missed")
                    continue
            self._sync(t)

    def _count(self, t: dict) -> bool:
        """Pull fills from the broker into the trade (idempotent). Returns True when the entry order is done."""
        if t.get("entry_pending"):
            if self.now_fn() < t.get("_next_entry_lookup_ms", 0):
                return False
            t["_next_entry_lookup_ms"] = self.now_fn() + 2000
            o = self.broker.lookup(f"{t['id']}:E")
            if o is None:
                sent = t.get("entry_submit_ms") or t.get("created_ms") or 0
                if self.now_fn() - sent < UNCONFIRMED_GIVE_UP_MS:
                    t["last_error"] = "Entry status unconfirmed. Check this order in your broker app before resuming."
                    return False
                # The broker has no order with this reference long after it was sent: the BUY never reached it.
                t["entry_pending"], t["last_error"] = False, None
                if t["state"] == "entry":
                    t["state"], t["reason"] = "skipped", "entry never reached the broker (checked by reference)"
                    self._rec(t, "skipped", reason=t["reason"])
                else:
                    self._rec(t, "entry_not_found")
                return True
            self._record_entry(t, o, t["entry_limit"])
            t["last_error"] = None
        entry_done = True
        if t["entry_order"]:
            e = self.broker.get(t["entry_order"])
            if e.filled_qty > t["filled_qty"]:
                t["filled_qty"], t["entry_price"] = e.filled_qty, e.avg_price
                self._rec(t, "filled", qty=e.filled_qty, price=e.avg_price)
            entry_done = e.status in DONE
            t["_entry_status"], t["_entry_reason"] = e.status, e.reason
        for oid in t.get("stop_history", []):
            so = self.broker.get(oid)
            counted = t.setdefault("stop_counted_by", {}).get(oid, 0)
            if so.filled_qty > counted:
                t["stop_counted_by"][oid] = so.filled_qty
                t["exit_qty"] += so.filled_qty - counted
                t["exit_value"] += (so.filled_qty - counted) * (so.avg_price or 0)
                t["exit_reason"] = t.get("exit_reason") or "safety stop at broker"
                self._rec(t, "stop_filled", qty=so.filled_qty - counted, price=so.avg_price)
        for oid in t["exit_orders"]:
            x = self.broker.get(oid)
            counted = t.setdefault("exit_counted", {}).get(oid, 0)
            if x.filled_qty > counted:
                t["exit_counted"][oid] = x.filled_qty
                t["exit_qty"] += x.filled_qty - counted
                t["exit_value"] += (x.filled_qty - counted) * (x.avg_price or 0)
                self._rec(t, "exit_filled", qty=x.filled_qty - counted, price=x.avg_price)
        return entry_done

    def _sync(self, t: dict) -> None:
        """Advance one trade from the broker's view of its orders. Safe to call repeatedly."""
        try:
            if pending := t.get("pending_sell"):
                if self.now_fn() < t.get("_next_sell_lookup_ms", 0):
                    return
                t["_next_sell_lookup_ms"] = self.now_fn() + 2000
                o = self.broker.lookup(pending["ref"])
                if o is None:
                    if self.now_fn() - (pending.get("ms") or 0) < UNCONFIRMED_GIVE_UP_MS:
                        t["last_error"] = "Sell order status unconfirmed. Check this order and position in your broker app."
                        return
                    # Never reached the broker: clear it so the stop / exit is sent again under the same reference
                    # (place() looks the reference up first, so a late arrival is adopted, never doubled).
                    t["pending_sell"], t["last_error"] = None, None
                    self._rec(t, "sell_not_found", ref=pending["ref"])
                else:
                    self._record_sell(t, o)
                    t["last_error"] = None
            entry_done = self._count(t)
            if t["state"] == "entry":
                if entry_done and t["filled_qty"] == 0:
                    why = (t.get("_entry_status") or "").lower()
                    t["state"], t["reason"] = "missed", f"entry {why}{': ' + t['_entry_reason'] if t.get('_entry_reason') else ''}"
                    self._rec(t, "missed")
                    return
                if entry_done and t["filled_qty"] > 0:
                    t["state"] = "open"
            if t["state"] == "exiting" and entry_done and t["filled_qty"] == 0:
                t["state"], t["reason"] = "missed", f"cancelled before fill ({t.get('exit_reason')})"
                self._rec(t, "missed")
                return
            if t["state"] == "open" and self.held(t) > 0:
                self._ensure_stop(t)
            if t["state"] == "exiting":
                self._advance_exit(t)
                entry_done = self._count(t)
            if t["state"] in ("open", "exiting") and t["filled_qty"] > 0 and self.held(t) == 0 and entry_done:
                self._finish(t)
        except BrokerError as e:
            self._err(t, e)

    def _ensure_stop(self, t: dict) -> None:
        if t["state"] == "exiting":
            return
        held = self.held(t)
        if t["stop_order"]:
            s = self.broker.get(t["stop_order"])
            if s.status == OPEN and s.qty - s.filled_qty == held:
                return
            if s.status == REJECTED:
                self._stop_failure(t, f"broker rejected the stop: {s.reason}")
                return
            if s.status == OPEN:                       # entry topped up (partial fills): resize the stop
                self.broker.cancel(s.id)
        entry = t["entry_price"]
        risk = max(entry - (t["p_sl"] or entry * 0.9), 0.05)
        trig = tick_down(entry - self.cfg.safety_stop_r * risk)
        if t.get("risk_alloc"):                       # budgeted trade: the broker stop may not risk more than its budget
            room = t["risk_alloc"] - real_cost_per_lot(entry, t["p_sl"] or entry, t["qty"])
            trig = max(trig, tick_up(entry - max(room, 0.0) / t["qty"]))
        n = len(t.setdefault("stop_history", []))
        try:
            self._place_sell(t, ref=f"{t['id']}:S{n}", qty=held, kind="SL_M", trigger=trig)
        except OrderSubmissionUnknown as e:
            self._err(t, e)
        except BrokerError as e:
            self._err(t, e)
            t["stop_failures"] = t.get("stop_failures", 0) + 1
            if t["stop_failures"] >= STOP_ATTEMPTS:
                self._stop_failure(t, f"stop could not be placed after {STOP_ATTEMPTS} attempts")

    def _place_sell(self, t: dict, *, ref: str, qty: int, kind: str, trigger: float | None = None) -> None:
        if self.name == "real" and hasattr(self.broker, "lookup"):
            t["pending_sell"] = {"ref": ref, "ms": self.now_fn()}
            self._rec(t, "sell_submitting", ref=ref, qty=qty, kind=kind, trigger=trigger)
            if self.persist_intent:
                try:
                    self.persist_intent(t)
                except Exception as e:  # noqa: BLE001 - still protect or close held positions during a DB outage
                    self.log(f"[real] sell intent saved to the local journal only: {type(e).__name__}")
        try:
            o = self.broker.place(ref=ref, instrument=t["instrument"], side="SELL", qty=qty, kind=kind, trigger=trigger)
        except OrderSubmissionUnknown:
            raise
        except BrokerError:
            if t.get("pending_sell"):
                t["pending_sell"] = None
                self._rec(t, "sell_not_submitted", ref=ref)
            raise
        self._record_sell(t, o)

    def _record_sell(self, t: dict, o) -> None:
        if t.get("pending_sell"):
            t["pending_sell"] = None
        if o.kind == "SL_M":
            t["stop_failures"] = 0
            t.setdefault("stop_history", []).append(o.id)
            t["stop_order"] = o.id
            self._rec(t, "stop_placed", trigger=o.trigger, qty=o.qty, order=o.to_json())
            if o.status == REJECTED:
                self._stop_failure(t, f"broker rejected the stop: {o.reason}")
        else:
            t["exit_orders"].append(o.id)
            self.orders_today += 1
            t["_exit_sent_ms"] = self.now_fn()
            self._rec(t, "exit_sent", qty=o.qty, order=o.to_json())
            if self.name == "real":
                self._exit_outcome(t, o)

    def _exit_outcome(self, t: dict, o) -> None:
        """Real only: a rejected exit is retried after a pause instead of every cycle; repeated rejections alert."""
        if o.status != REJECTED:
            t["exit_rejects"] = 0
            return
        n = t["exit_rejects"] = t.get("exit_rejects", 0) + 1
        t["_next_exit_ms"] = self.now_fn() + EXIT_REJECT_BACKOFF_MS * min(n, 6)
        t["last_error"] = f"exit rejected by the broker: {o.reason}"
        if n == EXIT_REJECT_ALERT:
            self.stop_failed = f"{n} exit orders rejected ({o.reason}) - close this position in your broker app"

    def _stop_failure(self, t: dict, why: str) -> None:
        """A position without a protective stop is closed at once; the hub then stops real trading for the day."""
        self.stop_failed = why
        t["state"] = "exiting"
        t["exit_reason"] = t.get("exit_reason") or why
        self._rec(t, "stop_failed", reason=why)

    def _advance_exit(self, t: dict) -> None:
        if t.get("entry_pending"):
            return
        if t["entry_order"]:
            e = self.broker.get(t["entry_order"])
            if e.status == OPEN:
                self.broker.cancel(e.id)                # keep asking until the broker confirms the cancel
                if self.broker.get(e.id).status == OPEN:
                    return                              # nothing is sold while the entry can still fill
                self._count(t)
        if t["stop_order"]:
            s = self.broker.get(t["stop_order"])
            if s.status == OPEN:
                self.broker.cancel(s.id)
                s = self.broker.get(s.id)
                if s.status == OPEN:
                    return                              # cancel not confirmed yet: never sell while the stop is live
                if self.name == "real":
                    self._count(t)                     # the stop may have filled while cancellation was pending
        working = [o for o in t["exit_orders"] if self.broker.get(o).status == OPEN]
        if working:
            if self.name == "real" and self.now_fn() - t.get("_exit_sent_ms", self.now_fn()) >= EXIT_REPRICE_MS:
                for oid in working:                     # not filled at its price: cancel, then send again next cycle
                    self.broker.cancel(oid)
                self._count(t)
            return
        if self.name == "real" and self.now_fn() < t.get("_next_exit_ms", 0):
            return                                      # the last exit was rejected: wait before trying again
        held = self.held(t)
        held = min(held, max(0, self.broker.position(t["instrument"])))
        if held <= 0:
            return
        n = len(t["exit_orders"])
        self._place_sell(t, ref=f"{t['id']}:X{n}", qty=held, kind="MARKET")

    def _finish(self, t: dict) -> None:
        t["state"], t["closed_ms"] = "closed", self.now_fn()
        t["exit_price"] = round(t["exit_value"] / t["exit_qty"], 4) if t["exit_qty"] else None
        cost = (real_cost_per_lot(t["entry_price"] or 0, t["exit_price"] or 0, t["filled_qty"]) if self.cfg.real_costs
                else self.cfg.cost_per_lot_inr * t["lots"])
        t["pnl"] = round((t["exit_value"] - (t["entry_price"] or 0) * t["filled_qty"]) - cost, 2)
        self._rec(t, "closed", pnl=t["pnl"], exit_price=t["exit_price"], reason=t.get("exit_reason"))

    def _err(self, t: dict, e: Exception) -> None:
        self.errors += 1
        t["last_error"] = str(e)[:200]
        self.log(f"[{self.name}] broker problem on {t['symbol']}: {e}")

    def snapshot(self) -> dict:
        keep = ("id", "call_id", "book", "und", "symbol", "state", "reason", "lots", "qty", "filled_qty", "exit_qty",
                "entry_price", "exit_price", "pnl", "exit_reason", "created_ms", "closed_ms", "entry_limit",
                "approval_expires_ms", "last_error")
        return {"trades": {t["call_id"]: {k: t.get(k) for k in keep} for t in self.trades.values()},
                "realized_pnl": round(self.realized_pnl(), 2), "unrealized_pnl": round(self.unrealized_pnl(), 2),
                "open": len(self.open_trades()), "orders_today": self.orders_today}
