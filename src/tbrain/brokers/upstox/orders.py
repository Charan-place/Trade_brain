"""UpstoxBroker: real orders on the owner's Upstox account, using the same daily Upstox login as the market data.

Selected with TBRAIN_REAL_BROKER=upstox. Upstox's trading API is free; orders are accepted only from the static IP
registered on the Upstox app (My Apps -> Static IPs), so this must run on the VM whose IP is registered.

Wire format (Upstox developer docs, upstox.com/developer/api-documentation):
  POST   https://api-hft.upstox.com/v3/order/place     -> {"status":"success","data":{"order_ids":[...]}}
  PUT    https://api-hft.upstox.com/v3/order/modify
  DELETE https://api-hft.upstox.com/v3/order/cancel?order_id=...
  GET    https://api.upstox.com/v2/order/details?order_id=...      (status, filled_quantity, average_price, tag, ...)
  GET    https://api.upstox.com/v2/order/retrieve-all              (today's order book, includes `tag`)
  GET    https://api.upstox.com/v2/portfolio/short-term-positions  (instrument_token, product, quantity)
  GET    https://api.upstox.com/v2/user/get-funds-and-margin       (data.equity.available_margin)
  GET    https://api.upstox.com/v2/user/profile, /v2/user/ip
  Errors: {"status":"error","errors":[{"error_code":"UDAPI...","message":"..."}]}; UDAPI1154 = not from the
  registered static IP; UDAPI100010 = order not found; UDAPI100040 = cancel of a finished order.

Safety (same contract as the Groww adapter):
  * Our ref becomes the order `tag` (<= 40 chars). Before placing, today's order book is searched for that tag; if
    an earlier attempt reached Upstox (e.g. the reply was lost) that order is returned instead of placing again.
  * A request whose outcome is unknown (timeout, 5xx) raises OrderSubmissionUnknown: the book then reconciles by tag.
  * A definite refusal (validation, margin, static IP...) comes back as a REJECTED order with Upstox's reason.
  * Exits are MARKET orders with Upstox's automatic market protection; protective stops are stop-limit (SL) orders.
  * disconnect() never logs out: the same token feeds the market data.
"""
from __future__ import annotations

import hashlib
import math
import threading
import time

from tbrain.brokers.upstox.http import headers
from tbrain.execution.broker import (CANCELLED, FILLED, OPEN, REJECTED, TICK, BrokerError, Order,
                                     OrderSubmissionUnknown, tick_down, tick_up)

ORDER_URL = "https://api-hft.upstox.com/v3/order"
API_URL = "https://api.upstox.com/v2"

_CANCELLED = {"cancelled", "cancelled after market order"}
_KIND_TO_TYPE = {"LIMIT": "LIMIT", "MARKET": "MARKET", "SL_M": "SL"}
_TYPE_TO_KIND = {"LIMIT": "LIMIT", "MARKET": "MARKET", "SL": "SL_M", "SL-M": "SL_M"}


def upstox_tag(ref: str) -> str:
    """Stable 20-char alphanumeric tag for one of our refs (Upstox allows up to 40 characters)."""
    return "TB" + hashlib.sha1(ref.encode()).hexdigest()[:18].upper()


def stop_limit_prices(trigger: float, buffer_pct: float = 0.0) -> tuple[float, float]:
    """(limit, trigger) for a protective SELL stop-limit: limit one tick under the trigger, or buffer_pct under it."""
    trig = tick_up(float(trigger))
    if not math.isfinite(trig) or trig <= TICK:
        raise BrokerError("protective sell requires a trigger above one tick")
    limit = round(trig - TICK, 2)
    if buffer_pct > 0:
        limit = min(limit, tick_down(trig * (1 - buffer_pct / 100)))
    return max(limit, TICK), trig


class UpstoxAPIError(BrokerError):
    def __init__(self, code: str, message: str, http_status: int):
        super().__init__(f"{code}: {message}"[:300])
        self.code, self.message, self.http_status = code, message, http_status


class UpstoxBroker:
    name = "upstox"
    remote = True                    # network calls: the execution hub runs real orders on its own thread

    def __init__(self, token_provider, client=None, timeout: float = 10.0, log=print, cache_ms: float = 700,
                 stop_limit_buffer_pct: float = 0.0, market_protection: int = -1, expected_ip: str = ""):
        """token_provider() -> today's Upstox access token ('' / None when not connected)."""
        if client is None:
            import httpx
            client = httpx.Client(timeout=timeout)
        self.http, self.token_provider, self.log = client, token_provider, log
        self.cache_ms = cache_ms
        self.stop_limit_buffer_pct = max(0.0, float(stop_limit_buffer_pct or 0))
        self.market_protection = int(market_protection)
        self.expected_ip = (expected_ip or "").strip()
        self._orders: dict[str, Order] = {}
        self._fetched: dict[str, float] = {}
        self._lock = threading.RLock()
        self._conn = (0.0, False)

    # ------------------------------------------------------------------ http
    def _token(self) -> str:
        try:
            tok = self.token_provider()
        except Exception as e:  # noqa: BLE001
            raise BrokerError(f"Upstox token unavailable: {type(e).__name__}") from None
        if not tok:
            raise BrokerError("Upstox is not connected today - click Connect Upstox")
        return tok

    def _req(self, method: str, url: str, *, params: dict | None = None, body: dict | None = None,
             order_write: bool = False) -> dict:
        extra = {"Content-Type": "application/json"} if body is not None else {}
        h = headers(self._token(), **extra)
        try:
            r = self.http.request(method, url, params=params, json=body, headers=h)
        except Exception as e:  # noqa: BLE001
            if order_write:
                raise OrderSubmissionUnknown(f"Upstox did not confirm the request: {type(e).__name__}") from None
            raise BrokerError(f"Upstox unreachable: {type(e).__name__}") from None
        try:
            j = r.json()
        except ValueError:
            j = {}
        if isinstance(j, list):
            j = {"status": "success", "data": j}
        if r.status_code >= 400 or (isinstance(j, dict) and j.get("status") == "error"):
            err = ((j.get("errors") or [{}]) if isinstance(j, dict) else [{}])[0] or {}
            code = str(err.get("error_code") or err.get("errorCode") or f"HTTP{r.status_code}")
            msg = str(err.get("message") or "request failed")
            raise UpstoxAPIError(code, msg, r.status_code)
        return j if isinstance(j, dict) else {}

    # ------------------------------------------------------------------ session
    @property
    def connected(self) -> bool:
        t, v = self._conn
        if time.monotonic() - t < 5:
            return v
        try:
            v = bool(self.token_provider())
        except Exception:  # noqa: BLE001
            v = False
        self._conn = (time.monotonic(), v)
        return v

    def connect(self) -> dict:
        """Dashboard 'Connect Upstox orders': check today's token, F&O access and the registered static IP."""
        prof = self._req("GET", f"{API_URL}/user/profile").get("data") or {}
        ex = prof.get("exchanges")
        if isinstance(ex, list) and not ({"NFO", "BFO"} & {str(x).upper() for x in ex}):
            raise BrokerError("F&O (NFO/BFO) is not enabled on this Upstox account")
        if prof.get("is_active") is False:
            raise BrokerError("this Upstox account is not active for trading")
        ips = self._req("GET", f"{API_URL}/user/ip").get("data") or {}
        registered = [x for x in (ips.get("primary_ip"), ips.get("secondary_ip")) if x]
        if not registered:
            raise BrokerError("no static IP is registered on the Upstox app (My Apps -> Static IPs)")
        if self.expected_ip and self.expected_ip not in registered:
            raise BrokerError(f"this server's IP {self.expected_ip} is not registered on the Upstox app "
                              f"(registered: {', '.join(registered)})")
        self._conn = (time.monotonic(), True)
        return {"connected": True, "static_ips": registered}

    def disconnect(self) -> None:
        """Nothing to do: the Upstox token also feeds market data, so it is never logged out from here."""
        self._conn = (0.0, False)

    # ------------------------------------------------------------------ contracts
    def supports(self, instrument: str) -> bool:
        return isinstance(instrument, str) and instrument.split("|", 1)[0] in ("NSE_FO", "BSE_FO")

    def matches(self, instrument: str, call: dict) -> tuple[bool, str | None]:
        """The call's instrument key comes from Upstox's own contract list, so it is the traded contract itself."""
        return (True, None) if self.supports(instrument) else (False, "not an NSE/BSE F&O contract")

    # ------------------------------------------------------------------ orders
    def place(self, *, ref: str, instrument: str, side: str, qty: int, kind: str,
              price: float | None = None, trigger: float | None = None) -> Order:
        with self._lock:
            self._token()
            if not self.supports(instrument):
                raise BrokerError(f"contract {instrument} is not an NSE/BSE F&O contract")
            if int(qty) <= 0:
                raise BrokerError("quantity must be positive")
            if kind not in _KIND_TO_TYPE or side not in ("BUY", "SELL"):
                raise BrokerError(f"unsupported order {side} {kind}")
            prev = self.lookup(ref)
            if prev is not None:
                return prev
            tag = upstox_tag(ref)
            px, trig = 0.0, 0.0
            if kind == "LIMIT":
                if price is None:
                    raise BrokerError("limit order without a price")
                px = float(price)
            elif kind == "SL_M":
                if side != "SELL" or trigger is None:
                    raise BrokerError("protective stops are SELL orders with a trigger")
                px, trig = stop_limit_prices(trigger, self.stop_limit_buffer_pct)
            body = {"quantity": int(qty), "product": "I", "validity": "DAY", "price": px, "tag": tag,
                    "instrument_token": instrument, "order_type": _KIND_TO_TYPE[kind], "transaction_type": side,
                    "disclosed_quantity": 0, "trigger_price": trig, "is_amo": False, "slice": False}
            if kind == "MARKET":
                body["market_protection"] = self.market_protection
            try:
                j = self._req("POST", f"{ORDER_URL}/place", body=body, order_write=True)
            except UpstoxAPIError as e:
                if e.http_status >= 500:
                    raise OrderSubmissionUnknown(f"Upstox did not confirm the order: {e}") from None
                if e.http_status in (401, 429):           # not placed: session expired / rate limited
                    raise BrokerError(str(e)) from None
                now = time.time() * 1000                  # a definite refusal: report it as a rejected order
                o = Order(id=f"rej:{tag}", ref=ref, instrument=instrument, side=side, qty=int(qty), kind=kind,
                          price=px or price, trigger=trig or trigger, status=REJECTED, reason=str(e)[:160],
                          placed_ms=now, updated_ms=now)
                self._orders[o.id] = o
                return o
            ids = (j.get("data") or {}).get("order_ids") or []
            if not ids:
                raise OrderSubmissionUnknown("Upstox replied without an order ID")
            oid = str(ids[0])
            o = Order(id=oid, ref=ref, instrument=instrument, side=side, qty=int(qty), kind=kind,
                      price=px if kind != "MARKET" else None, trigger=trig or None, placed_ms=time.time() * 1000)
            self._orders[oid] = o
            try:
                return self._refresh(oid, force=True)
            except BrokerError:
                return o                                  # acknowledged: keep it so the caller can poll or cancel it

    def lookup(self, ref: str) -> Order | None:
        """Today's order placed with this ref, or None. Raises BrokerError when the order book cannot be read."""
        with self._lock:
            tag = upstox_tag(ref)
            rows = self._req("GET", f"{API_URL}/order/retrieve-all").get("data") or []
            mine = [r for r in rows if isinstance(r, dict) and r.get("tag") == tag and r.get("order_id")]
            if not mine:
                return None
            row = max(mine, key=lambda r: str(r.get("order_timestamp") or ""))
            return self._adopt(row, ref)

    def _adopt(self, row: dict, ref: str = "") -> Order:
        oid = str(row["order_id"])
        o = self._orders.get(oid)
        if o is None:
            trig = row.get("trigger_price")
            o = Order(id=oid, ref=ref or str(row.get("tag") or ""), instrument=str(row.get("instrument_token") or ""),
                      side=str(row.get("transaction_type") or "").upper(), qty=int(row.get("quantity") or 0),
                      kind=_TYPE_TO_KIND.get(str(row.get("order_type") or "").upper(), "LIMIT"),
                      price=row.get("price"), trigger=float(trig) if trig else None, placed_ms=time.time() * 1000)
            self._orders[oid] = o
        return self._refresh(oid, details=row)

    def _refresh(self, oid: str, force: bool = False, details: dict | None = None) -> Order:
        o = self._orders[oid]
        now = time.time() * 1000
        if details is None:
            if not force and o.status in (FILLED, CANCELLED, REJECTED):
                return o
            if not force and now - self._fetched.get(oid, 0) < self.cache_ms:
                return o
            details = self._req("GET", f"{API_URL}/order/details", params={"order_id": oid}).get("data") or {}
        if not details.get("status"):
            raise BrokerError("Upstox order detail is missing its status")
        self._fetched[oid] = now
        st = str(details.get("status")).strip().lower()
        filled = int(details.get("filled_quantity") or 0)
        if filled:
            avg = details.get("average_price")
            o.filled_qty, o.avg_price = filled, float(avg) if avg else o.avg_price
        if st == "complete" and filled >= o.qty:
            o.status = FILLED
        elif st in _CANCELLED:
            o.status = CANCELLED
        elif st == "rejected":
            o.status, o.reason = REJECTED, str(details.get("status_message") or st)[:160]
        else:
            o.status = OPEN                       # open / trigger pending / validation pending / *_pending ...
        if details.get("trigger_price"):
            try:
                o.trigger = float(details["trigger_price"])
            except (TypeError, ValueError):
                pass
        o.updated_ms = now
        return o

    def get(self, order_id: str) -> Order:
        with self._lock:
            if order_id.startswith("rej:"):
                return self._orders.get(order_id) or Order(order_id, "", "", "", 0, "", status=REJECTED)
            if order_id not in self._orders:              # e.g. after a recorder restart
                d = self._req("GET", f"{API_URL}/order/details", params={"order_id": order_id}).get("data") or {}
                if not d.get("order_id"):
                    raise BrokerError(f"Upstox has no order {order_id}")
                return self._adopt(d)
            return self._refresh(order_id)

    def cancel(self, order_id: str) -> Order:
        with self._lock:
            o = self.get(order_id)
            if o.status != OPEN:
                return o
            try:
                self._req("DELETE", f"{ORDER_URL}/cancel", params={"order_id": order_id})
            except UpstoxAPIError as e:
                if e.code != "UDAPI100040":               # already complete / cancelled / rejected: just re-read it
                    raise
            return self._refresh(order_id, force=True)

    def modify(self, order_id: str, *, price: float | None = None, trigger: float | None = None) -> Order:
        with self._lock:
            o = self.get(order_id)
            if o.status != OPEN:
                return o
            px, trig = price if price is not None else (o.price or 0.0), trigger if trigger is not None else (o.trigger or 0.0)
            if o.kind == "SL_M":
                px, trig = stop_limit_prices(trig, self.stop_limit_buffer_pct)
            body = {"order_id": order_id, "quantity": o.qty - o.filled_qty, "validity": "DAY", "price": float(px or 0),
                    "order_type": _KIND_TO_TYPE[o.kind], "trigger_price": float(trig or 0)}
            if o.kind == "MARKET":
                body["market_protection"] = self.market_protection
            self._req("PUT", f"{ORDER_URL}/modify", body=body)
            o.price = px if o.kind != "MARKET" else o.price
            o.trigger = trig or o.trigger
            return self._refresh(order_id, force=True)

    # ------------------------------------------------------------------ account / market
    def position(self, instrument: str) -> int:
        with self._lock:
            rows = self._req("GET", f"{API_URL}/portfolio/short-term-positions").get("data")
            if not isinstance(rows, list):
                raise BrokerError("Upstox position response is missing positions")
            return sum(int(r.get("quantity") or 0) for r in rows
                       if r.get("instrument_token") == instrument and str(r.get("product") or "").upper() == "I")

    def funds(self) -> float | None:
        with self._lock:
            eq = (self._req("GET", f"{API_URL}/user/get-funds-and-margin").get("data") or {}).get("equity") or {}
            v = eq.get("available_margin")
            return float(v) if v is not None else None

    def quote(self, instrument: str) -> dict | None:
        with self._lock:
            data = self._req("GET", f"{API_URL}/market-quote/quotes", params={"instrument_key": instrument}).get("data") or {}
            rows = [v for v in data.values() if isinstance(v, dict)]
            row = next((v for v in rows if v.get("instrument_token") == instrument), rows[0] if len(rows) == 1 else None)
            if row is None:
                return None
            depth = row.get("depth") or {}
            best = lambda side: ((depth.get(side) or [{}])[0] or {}).get("price") or None  # noqa: E731
            return {"bp1": best("buy"), "ap1": best("sell"), "ltp": row.get("last_price")}
