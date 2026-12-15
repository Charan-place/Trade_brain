"""Real-money guards: stop for the day, the daily loss budget, and positions that cannot be protected."""
from datetime import datetime

import pytest

from tbrain.config import Settings
from tbrain.execution.broker import REJECTED, BrokerError
from tbrain.execution.hub import ExecutionHub
from tbrain.runtime_settings import DictSettings, FileSettings
from tbrain.signals.engine import real_cost_per_lot
from tbrain.timeutil import IST
from tbrain.ui.server import real_action

from tests.test_execution import CONFIRM_PHRASE, INS, FakeReal, S, call, feed, hub_with, ms, q, turn_on

DAY = "2026-10-26"
NEXT_DAY_10AM = datetime(2026, 10, 27, 10, 0, tzinfo=IST).timestamp() * 1000


def live(**kw):
    kw.setdefault("real_daily_loss_cap", 1000.0)
    h, store, rb, clock = hub_with(**kw)
    turn_on(h, store)
    feed(h, clock, {INS: q(100.0, 100.4)}, rb)
    return h, store, rb, clock


def trade(h, cid="c1"):
    return h.snapshot()["real"]["trades"][cid]


def buys(rb):
    return [o for o in rb.orders.values() if o.side == "BUY"]


def test_default_daily_cap_and_its_ceiling_are_1000_rupees():
    s = Settings()
    assert s.real_daily_loss_cap == 1000.0 and s.real_loss_cap_max == 1000.0


def test_stop_button_sells_open_positions_blocks_new_ones_and_cannot_be_undone_that_day():
    h, store, rb, clock = live()
    h.on_event("issue", call())
    assert rb.position(INS) == 65
    store.halt_today("STOP button pressed", DAY)
    feed(h, clock, {INS: q(101.0, 101.4)}, rb, adv_s=3)
    feed(h, clock, {INS: q(101.0, 101.4)}, rb, adv_s=3)
    assert rb.position(INS) == 0 and trade(h)["state"] == "closed"
    store.set_real(on=True)                                   # even if something writes the switch back on
    feed(h, clock, {INS: q(100.0, 100.4)}, rb, adv_s=3)
    h.on_event("issue", call("c2"))
    assert len(buys(rb)) == 1 and "stopped for today" in trade(h, "c2")["reason"]
    status = h.snapshot()["real_status"]
    assert status["on"] is False and status["halted"] == "STOP button pressed"


def test_stop_survives_a_restart_and_expires_the_next_day():
    h, store, rb, clock = live()
    store.halt_today("STOP button pressed", DAY)
    again = ExecutionHub(S(), store, log=lambda *a: None, real_broker=FakeReal(clock), now_fn=clock)
    store.set_real(on=True)
    again._poll(force=True)
    assert again.real_on is False and again.halt_reason() == "STOP button pressed"
    clock.t = NEXT_DAY_10AM
    again._poll(force=True)
    assert again.halt_reason() is None and again.real_on is False     # new day: still off until the owner turns it on
    turn_on(again, store)
    assert again.real_on is True


def test_other_settings_writes_cannot_erase_the_stop(tmp_path):
    for store in (DictSettings({}), FileSettings(tmp_path / "s.json")):
        store.halt_today("first", DAY)
        store.set_real(on=True, loss_cap=900, why_off=None)
        store.update({"dd_stop": True})
        store.push_command("exit_all")
        assert store.halt_today("second", DAY) == "first" and store.halted(DAY) == "first"


def test_unreadable_stop_state_refuses_new_entries(tmp_path):
    store = FileSettings(tmp_path / "s.json")
    (tmp_path / "halt.json").write_text("{broken")
    with pytest.raises(ValueError):
        store.halted(DAY)
    h, mem, rb, clock = live()

    def boom(day=None):
        raise OSError("unreachable")
    mem.halted = boom
    h.on_event("issue", call())
    assert buys(rb) == [] and "stop state" in trade(h)["reason"]


def test_manual_exit_still_works_when_the_stop_state_cannot_be_read():
    h, store, rb, clock = live()
    h.on_event("issue", call())

    def boom(day=None):
        raise OSError("unreachable")
    store.halted, h._halt = boom, None
    c = store.push_command("exit_all")
    feed(h, clock, {INS: q(101.0, 101.4)}, rb, adv_s=3)
    feed(h, clock, {INS: q(101.0, 101.4)}, rb, adv_s=3)
    assert c["kind"] == "exit_all" and rb.position(INS) == 0 and h.real_on is False


def test_trade_risking_more_than_the_daily_cap_is_not_taken():
    h, store, rb, clock = live()
    h.on_event("issue", call(p_sl=80.0))                      # about 20 x 65 = 1,300 plus charges
    assert buys(rb) == [] and "exceeds" in trade(h)["reason"]


def test_a_second_trade_must_fit_into_what_the_first_one_left():
    h, store, rb, clock = live()
    h.on_event("issue", call("c1"))                           # about 750 reserved
    h.on_event("issue", call("c2"))
    assert len(buys(rb)) == 1 and "left of the daily cap" in trade(h, "c2")["reason"]


def test_losses_shrink_the_budget_but_profits_do_not_enlarge_it():
    h, store, rb, clock = live()
    h.on_event("issue", call("c1"))
    feed(h, clock, {INS: q(96.0, 96.4)}, rb)
    h.on_event("close", {"id": "c1", "outcome": "TIME"})      # loses roughly 350
    feed(h, clock, {INS: q(100.0, 100.4)}, rb, adv_s=6)
    h.on_event("issue", call("c2"))
    assert "exceeds" in trade(h, "c2")["reason"]
    h2, store2, rb2, clock2 = live()
    h2.on_event("issue", call("c1"))
    feed(h2, clock2, {INS: q(130.0, 130.4)}, rb2)
    h2.on_event("close", {"id": "c1", "outcome": "T2"})
    feed(h2, clock2, {INS: q(100.0, 100.4)}, rb2, adv_s=6)
    h2.on_event("issue", call("c2", p_sl=80.0))
    assert "exceeds" in trade(h2, "c2")["reason"]


def test_broker_stop_never_risks_more_than_the_budget_of_the_trade():
    h, store, rb, clock = live()
    h.on_event("issue", call())
    t = h.real.trades["real:c1"]
    trig = rb.get(t["stop_order"]).trigger
    loss_at_stop = (t["entry_price"] - trig) * t["qty"] + real_cost_per_lot(t["entry_price"], 90.0, t["qty"])
    assert trig > 100.4 - 2 * (100.4 - 90.0) and loss_at_stop <= t["risk_alloc"] + 0.01 <= 1000.01


def test_reaching_the_loss_cap_stops_the_day():
    h, store, rb, clock = live()
    h.on_event("issue", call())
    feed(h, clock, {INS: q(84.0, 84.4)}, rb, adv_s=3)         # gap through the stop
    feed(h, clock, {INS: q(84.0, 84.4)}, rb, adv_s=3)
    assert rb.position(INS) == 0 and "loss cap" in store.halted(DAY)
    assert real_action(store, "/api/real", {"loss_cap": 1000}, 1000)[0] == 200 and "loss cap" in store.halted(DAY)


@pytest.mark.parametrize("how", ["rejected", "error"])
def test_position_without_a_protective_stop_is_sold_and_the_day_is_stopped(how):
    h, store, rb, clock = live()
    real_place = rb.place

    def place(**kw):
        if kw["kind"] != "SL_M":
            return real_place(**kw)
        if how == "error":
            raise BrokerError("order type not allowed")
        o = real_place(**dict(kw, trigger=0.05))
        o.status, o.reason = REJECTED, "SL-M not allowed"
        return o
    rb.place = place
    h.on_event("issue", call())
    for _ in range(6):
        feed(h, clock, {INS: q(100.0, 100.4)}, rb, adv_s=2)
    assert rb.position(INS) == 0 and "could not be protected" in store.halted(DAY)
    h.on_event("issue", call("c2"))
    assert len(buys(rb)) == 1


def test_approving_after_the_stop_places_no_order():
    h, store, rb, clock = live(real_confirm_each=True)
    h.on_event("issue", call())
    assert trade(h)["state"] == "approval"
    store.halt_today("STOP button pressed", DAY)
    h._command({"id": "x", "kind": "approve", "call_id": "c1"})
    assert buys(rb) == [] and trade(h)["state"] == "skipped"


def test_dashboard_stop_action_locks_the_switch(tmp_path):
    store = FileSettings(tmp_path / "s.json")
    code, out = real_action(store, "/api/real", {"halt_today": True}, 1000)
    assert code == 200 and out["halted"] == "STOP button pressed" and out["real"]["on"] is False
    code, out = real_action(store, "/api/real", {"on": True, "confirm": CONFIRM_PHRASE}, 1000)
    assert code == 409 and store.get_real()["on"] is False


def test_web_app_stop_action_locks_the_switch():
    pytest.importorskip("fastapi")
    from tests.test_execution import _web
    c, _ = _web(owner=True)
    assert c.post("/api/real", json={"halt_today": True}).json()["halted"] == "STOP button pressed"
    assert c.post("/api/real", json={"on": True, "confirm": CONFIRM_PHRASE}).status_code == 409
    viewer, _ = _web(owner=False)
    assert viewer.post("/api/real", json={"halt_today": True}).status_code == 403
