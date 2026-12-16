"""Real orders on Upstox: UpstoxBroker against a fake Upstox that speaks the documented wire format
(v3 place/modify/cancel on api-hft, v2 order details / order book / positions / funds / profile / ip on api)."""
import itertools
import json
import time

import httpx
import pytest

from tbrain.brokers.upstox.orders import UpstoxBroker, stop_limit_prices, upstox_tag
from tbrain.execution.broker import CANCELLED, FILLED, OPEN, REJECTED, BrokerError, OrderSubmissionUnknown

INS = "NSE_FO|35003"


class FakeUpstox:
    ids = itertools.count(250000000000001)

    def __init__(self):
        self.orders: dict[str, dict] = {}
        self.pos: dict[str, int] = {}
        self.bid, self.ask = 99.6, 100.0
        self.calls: list[tuple] = []
        self.fail_place = 0          # the request dies before Upstox sees it
        self.lose_reply = 0          # Upstox placed the order but the reply never arrived
        self.reject = None           # (http status, error_code, message) for the next place
        self.ips = {"primary_ip": "13.233.1.2", "secondary_ip": None}
        self.exchanges = ["NSE", "NFO", "BSE", "BFO"]
        self.fill_sell_limits = True

    def err(self, status, code, msg):
        return httpx.Response(status, json={"status": "error", "errors": [{"error_code": code, "message": msg,
                                                                            "property_path": None, "invalid_value": None}]})

    def _fill(self, o):
        if o["status"] not in ("open", "trigger pending"):
            return
        px = None
        if o["transaction_type"] == "BUY" and (o["order_type"] == "MARKET" or self.ask <= o["price"] + 1e-9):
            px = self.ask
        if o["transaction_type"] == "SELL":
            if o["order_type"] == "MARKET":
                px = self.bid
            elif o["order_type"] == "SL" and self.bid <= o["trigger_price"] and self.bid >= o["price"]:
                px = self.bid
            elif o["order_type"] == "LIMIT" and self.fill_sell_limits and self.bid >= o["price"]:
                px = self.bid
        if px is None:
            return
        q = o["quantity"] - o["filled_quantity"]
        o.update(filled_quantity=o["quantity"], average_price=px, status="complete")
        self.pos[o["instrument_token"]] = self.pos.get(o["instrument_token"], 0) + (q if o["transaction_type"] == "BUY" else -q)

    def __call__(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer tok"
        path, q = req.url.path, dict(req.url.params)
        body = json.loads(req.content) if req.content else {}
        self.calls.append((req.method, path, body or q))
        if path == "/v3/order/place":
            assert req.url.host == "api-hft.upstox.com"
            assert body["product"] == "I" and body["validity"] == "DAY" and len(body["tag"]) <= 40
            if self.fail_place:
                self.fail_place -= 1
                raise httpx.ConnectTimeout("timed out")
            if self.reject:
                (st, code, msg), self.reject = self.reject, None
                return self.err(st, code, msg)
            oid = str(next(self.ids))
            o = {**{k: body[k] for k in ("quantity", "price", "tag", "instrument_token", "order_type",
                                          "transaction_type", "trigger_price")},
                 "order_id": oid, "status": "trigger pending" if body["order_type"] == "SL" else "open",
                 "filled_quantity": 0, "average_price": 0.0, "status_message": None, "product": "I",
                 "order_timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
            self.orders[oid] = o
            self._fill(o)
            if self.lose_reply:
                self.lose_reply -= 1
                raise httpx.ReadTimeout("reply lost after Upstox accepted the order")
            return httpx.Response(200, json={"status": "success", "data": {"order_ids": [oid]}, "metadata": {"latency": 30}})
        if path == "/v3/order/modify":
            o = self.orders.get(body["order_id"])
            if o is None:
                return self.err(400, "UDAPI100010", "Order not found")
            o.update(price=body["price"], trigger_price=body["trigger_price"])
            return httpx.Response(200, json={"status": "success", "data": {"order_id": o["order_id"]}})
        if path == "/v3/order/cancel":
            o = self.orders.get(q["order_id"])
            if o is None:
                return self.err(400, "UDAPI100010", "Order not found")
            if o["status"] in ("complete", "cancelled", "rejected"):
                return self.err(400, "UDAPI100040", "Cancel not allowed")
            o["status"] = "cancelled"
            return httpx.Response(200, json={"status": "success", "data": {"order_id": o["order_id"]}})
        if path == "/v2/order/details":
            o = self.orders.get(q["order_id"])
            if o is None:
                return self.err(400, "UDAPI100010", "Order not found")
            self._fill(o)
            return httpx.Response(200, json={"status": "success", "data": dict(o)})
        if path == "/v2/order/retrieve-all":
            return httpx.Response(200, json={"status": "success", "data": [dict(o) for o in self.orders.values()]})
        if path == "/v2/portfolio/short-term-positions":
            return httpx.Response(200, json={"status": "success", "data": [
                {"instrument_token": k, "product": "I", "quantity": v} for k, v in self.pos.items()]})
        if path == "/v2/user/get-funds-and-margin":
            return httpx.Response(200, json={"status": "success", "data": {"equity": {"available_margin": 50000.0}}})
        if path == "/v2/user/profile":
            return httpx.Response(200, json={"status": "success", "data": {"exchanges": self.exchanges, "is_active": True}})
        if path == "/v2/user/ip":
            return httpx.Response(200, json={"status": "success", "data": self.ips})
        if path == "/v2/market-quote/quotes":
            return httpx.Response(200, json={"status": "success", "data": {"NSE_FO:NIFTY26OCT22600PE": {
                "instrument_token": q["instrument_key"], "last_price": 99.8,
                "depth": {"buy": [{"price": self.bid, "quantity": 650}], "sell": [{"price": self.ask, "quantity": 650}]}}}})
        return httpx.Response(404, json={"status": "error", "errors": [{"error_code": "X", "message": path}]})


def ub(fake=None, token="tok", **kw):
    fake = fake or FakeUpstox()
    b = UpstoxBroker(lambda: token, client=httpx.Client(transport=httpx.MockTransport(fake)), log=lambda *a: None,
                     cache_ms=0, **kw)
    return b, fake


def places(fake):
    return [c[2] for c in fake.calls if c[1] == "/v3/order/place"]


def test_place_fill_stop_modify_cancel_and_account_calls():
    b, f = ub()
    o = b.place(ref="real:c1:E", instrument=INS, side="BUY", qty=65, kind="LIMIT", price=100.0)
    assert o.status == FILLED and o.filled_qty == 65 and o.avg_price == 100.0
    s = b.place(ref="real:c1:S0", instrument=INS, side="SELL", qty=65, kind="SL_M", trigger=80.0)
    assert s.status == OPEN and f.orders[s.id]["status"] == "trigger pending"
    sent = places(f)[-1]
    assert (sent["order_type"], sent["price"], sent["trigger_price"]) == ("SL", 79.95, 80.0)
    assert b.modify(s.id, trigger=90.0).trigger == 90.0 and f.orders[s.id]["price"] == 89.95
    assert b.cancel(s.id).status == CANCELLED
    assert b.cancel(s.id).status == CANCELLED                  # cancelling a finished order is harmless
    assert b.position(INS) == 65 and b.funds() == 50000.0
    assert b.quote(INS) == {"bp1": 99.6, "ap1": 100.0, "ltp": 99.8}
    assert b.supports(INS) and b.supports("BSE_FO|868062") and not b.supports("NSE_EQ|INE002A01018")


def test_market_exit_uses_automatic_market_protection():
    b, f = ub()
    b.place(ref="real:m:E", instrument=INS, side="BUY", qty=65, kind="LIMIT", price=100.0)
    x = b.place(ref="real:m:X0", instrument=INS, side="SELL", qty=65, kind="MARKET")
    assert x.status == FILLED and places(f)[-1]["market_protection"] == -1 and f.pos[INS] == 0


def test_lost_reply_is_recovered_by_tag_never_duplicated():
    b, f = ub()
    f.lose_reply = 1
    with pytest.raises(OrderSubmissionUnknown):
        b.place(ref="real:c2:E", instrument=INS, side="BUY", qty=65, kind="LIMIT", price=100.0)
    o = b.place(ref="real:c2:E", instrument=INS, side="BUY", qty=65, kind="LIMIT", price=100.0)   # retry
    assert len(places(f)) == 1 and o.filled_qty == 65 and f.orders[o.id]["tag"] == upstox_tag("real:c2:E")
    assert b.lookup("real:c2:E").id == o.id and b.lookup("real:other:E") is None


def test_refusals_come_back_as_rejected_orders_with_upstox_reason():
    b, f = ub()
    f.reject = (403, "UDAPI1154", "Access to this API is blocked due to static IP restrictions.")
    o = b.place(ref="real:ip:E", instrument=INS, side="BUY", qty=65, kind="LIMIT", price=100.0)
    assert o.status == REJECTED and "UDAPI1154" in o.reason and "static IP" in o.reason
    assert b.get(o.id).status == REJECTED


def test_unknown_outcomes_and_retryable_errors_are_told_apart():
    b, f = ub()
    f.reject = (503, "UDAPI100500", "Service unavailable")
    with pytest.raises(OrderSubmissionUnknown):
        b.place(ref="real:5xx:E", instrument=INS, side="BUY", qty=65, kind="LIMIT", price=100.0)
    f.reject = (429, "UDAPI10005", "Too Many Request Sent")
    with pytest.raises(BrokerError) as e:
        b.place(ref="real:429:E", instrument=INS, side="BUY", qty=65, kind="LIMIT", price=100.0)
    assert not isinstance(e.value, OrderSubmissionUnknown)
    f.fail_place = 1
    with pytest.raises(OrderSubmissionUnknown):
        b.place(ref="real:net:E", instrument=INS, side="BUY", qty=65, kind="LIMIT", price=100.0)


def test_not_connected_without_todays_token_and_nothing_is_sent():
    b, f = ub(token="")
    assert b.connected is False
    with pytest.raises(BrokerError, match="Connect Upstox"):
        b.place(ref="real:x:E", instrument=INS, side="BUY", qty=65, kind="LIMIT", price=100.0)
    assert not f.calls
    b.disconnect()                                              # never logs the data feed out


def test_connect_checks_fno_and_the_registered_static_ip():
    b, f = ub(expected_ip="13.233.1.2")
    assert b.connect() == {"connected": True, "static_ips": ["13.233.1.2"]}
    b2, _ = ub(f, expected_ip="3.3.3.3")
    with pytest.raises(BrokerError, match="not registered"):
        b2.connect()
    f.ips = {"primary_ip": None, "secondary_ip": None}
    with pytest.raises(BrokerError, match="no static IP"):
        b.connect()
    f.ips, f.exchanges = {"primary_ip": "13.233.1.2"}, ["NSE", "BSE"]
    with pytest.raises(BrokerError, match="F&O"):
        b.connect()


def test_restarted_recorder_can_read_and_cancel_an_existing_stop():
    b, f = ub()
    b.place(ref="real:r:E", instrument=INS, side="BUY", qty=65, kind="LIMIT", price=100.0)
    stop = b.place(ref="real:r:S0", instrument=INS, side="SELL", qty=65, kind="SL_M", trigger=80.0)
    fresh, _ = ub(f)
    again = fresh.get(stop.id)
    assert (again.instrument, again.qty, again.kind, again.trigger) == (INS, 65, "SL_M", 80.0)
    assert fresh.cancel(stop.id).status == CANCELLED


def test_stop_limit_prices_on_the_tick_grid():
    assert stop_limit_prices(80.0) == (79.95, 80.0)
    assert stop_limit_prices(80.02) == (80.0, 80.05)
    assert stop_limit_prices(80.0, buffer_pct=5) == (76.0, 80.0)
    with pytest.raises(BrokerError):
        stop_limit_prices(0.05)


# ---------------------------------------------------------------- the real book on Upstox

CALL = {"instrument_key": INS, "lot": 65, "entry": 100.0, "p_sl": 90.0}


def _book(b, tmp_path=None):
    from tbrain.execution.book import TradeBook
    clock = [time.time() * 1000]
    return TradeBook("real", b, store_dir=tmp_path, now_fn=lambda: clock[0], log=lambda *a: None), clock


def test_full_real_trade_on_upstox_entry_stop_exit(tmp_path):
    b, f = ub()
    book, clock = _book(b, tmp_path)
    t = book.on_issue(dict(CALL, id="u1"))
    assert t["state"] == "open" and t["filled_qty"] == 65 and t["stop_order"]
    assert f.orders[t["stop_order"]]["order_type"] == "SL"
    f.bid = 104.0
    book.exit(t["id"], "signal T2")
    assert t["state"] == "closed" and f.pos[INS] == 0
    assert f.orders[t["stop_order"]]["status"] == "cancelled"                 # stop cancelled before the sell
    assert [p["order_type"] for p in places(f)] == ["LIMIT", "SL", "MARKET"]
    assert t["pnl"] < (104.0 - 100.0) * 65                                    # real charges deducted


def test_real_book_on_upstox_recovers_a_lost_entry_reply_after_restart(tmp_path):
    b, f = ub()
    f.lose_reply = 1
    book, _ = _book(b, tmp_path)
    assert book.on_issue(dict(CALL, id="lost"))["entry_pending"] is True
    restarted, _ = _book(ub(f)[0], tmp_path)
    restarted.tick()
    tr = restarted.trades["real:lost"]
    assert tr["state"] == "open" and tr["filled_qty"] == 65 and tr["stop_order"]
    assert [p["transaction_type"] for p in places(f)] == ["BUY", "SELL"]      # one BUY only


def test_static_ip_refusal_skips_the_entry_with_a_clear_reason():
    b, f = ub()
    f.reject = (403, "UDAPI1154", "Access to this API is blocked due to static IP restrictions.")
    book, _ = _book(b)
    t = book.on_issue(dict(CALL, id="ip"))
    assert t["state"] == "skipped" and "static IP" in t["reason"] and not f.pos


# ---------------------------------------------------------------- settings and wiring

def test_settings_select_upstox_and_validate(monkeypatch):
    from tbrain.config import Settings
    for k in ("TBRAIN_REAL_BROKER", "UPSTOX_MARKET_PROTECTION", "TBRAIN_REAL_STOP_LIMIT_BUFFER_PCT", "UPSTOX_STATIC_IP"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr("tbrain.config.load_env", lambda: {"TBRAIN_REAL_BROKER": "upstox", "UPSTOX_STATIC_IP": "13.233.1.2",
                                                           "TBRAIN_REAL_STOP_LIMIT_BUFFER_PCT": "2"})
    s = Settings.load()
    rb = s.order_broker(token_provider=lambda: "tok")
    assert isinstance(rb, UpstoxBroker) and rb.expected_ip == "13.233.1.2" and rb.stop_limit_buffer_pct == 2
    assert rb.market_protection == -1 and rb.remote is True
    for bad in ({"TBRAIN_REAL_BROKER": "zerodha"}, {"TBRAIN_REAL_BROKER": "upstox", "UPSTOX_MARKET_PROTECTION": "0"},
                {"TBRAIN_REAL_BROKER": "upstox", "UPSTOX_MARKET_PROTECTION": "40"}):
        monkeypatch.setattr("tbrain.config.load_env", lambda bad=bad: bad)
        with pytest.raises(RuntimeError):
            Settings.load()


def test_offline_status_reports_upstox_and_its_login_state():
    from tbrain.config import Settings
    from tbrain.runtime_settings import DictSettings
    from tbrain.ui.server import offline_real_status
    s = Settings(real_broker="upstox")
    st = offline_real_status(s, DictSettings({}), broker_factory=lambda: ub(token="")[0])
    assert st["configured"] and st["broker"] == "upstox" and not st["connected"] and "connect upstox" in st["note"].lower()
    st = offline_real_status(s, DictSettings({}), broker_factory=lambda: ub()[0])
    assert st["connected"] is True
