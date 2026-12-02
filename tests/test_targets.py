"""Batch tracking-target adjustments and optimality re-checks at issue time."""

import re

import pytest

from app import create_app
from app.planner import StockSpec, max_lots_for, search_lots


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "desk.sqlite3"))
    app.config.update(TESTING=True)
    return app.test_client()


def state(client):
    return client.get("/api/state").get_json()


def trial_token(resp):
    assert resp.status_code == 200
    match = re.search(rb'name="token" value="([^"]+)"', resp.data)
    assert match, "trial page must offer a confirm button"
    return match.group(1).decode()


def optimum_lots(rows, available):
    specs = [
        StockSpec(
            r["code"], r["projected"], r["target"], r["lot_size"],
            r["price_cents"],
            max_lots_for(r["projected"], r["target"], r["lot_size"]),
        )
        for r in rows
    ]
    plan = search_lots(specs, available)
    return {s.code: lots for s, lots in zip(specs, plan.lots) if lots > 0}, plan


def setup_book(client, cash, rows):
    resp = client.post("/setup", data={
        "cash": cash,
        "code": [r[0] for r in rows],
        "held": [str(r[1]) for r in rows],
        "target": [str(r[2]) for r in rows],
        "lot_size": [str(r[3]) for r in rows],
        "price": [r[4] for r in rows],
    })
    assert resp.status_code == 302


def test_rejects_target_below_held_plus_pending_and_changes_nothing(client):
    # One stock with a pending order so projected = held + remainder shares.
    setup_book(client, "1000.00", [("AAA", 0, 1000, 100, "10.00")])
    token = trial_token(client.post("/trial"))
    issued = client.post("/issue", data={"token": token})
    assert issued.status_code == 302
    before = state(client)
    order = before["orders"][0]
    pending_shares = order["lots_remaining"] * order["lot_size"]
    assert pending_shares > 0

    too_low = pending_shares - 1
    resp = client.post("/targets", data={"code": ["AAA"], "target": [str(too_low)]})
    assert resp.status_code == 400
    page = resp.data.decode()
    assert "AAA" in page
    assert "现持与余单" in page

    after = state(client)
    stock = next(r for r in after["stocks"] if r["code"] == "AAA")
    assert stock["target"] == 1000  # whole batch untouched
    assert after["cash"] == before["cash"]
    assert after["locked"] == before["locked"]
    assert len(after["orders"]) == len(before["orders"])


def test_batch_update_changes_all_targets_and_keeps_the_book(client):
    setup_book(client, "1000.00", [
        ("AAA", 0, 1000, 100, "1.00"),
        ("BBB", 100, 800, 100, "1.00"),
    ])
    token = trial_token(client.post("/trial"))
    client.post("/issue", data={"token": token})
    before = state(client)

    resp = client.post("/targets", data={
        "code": ["AAA", "BBB"], "target": ["2000", "1500"],
    })
    assert resp.status_code == 302
    after = state(client)
    targets = {r["code"]: r["target"] for r in after["stocks"]}
    assert targets == {"AAA": 2000, "BBB": 1500}
    # Same account, same orders, same ledger, same basket ordering.
    assert [r["code"] for r in after["stocks"]] == ["AAA", "BBB"]
    assert after["cash"] == before["cash"]
    assert after["locked"] == before["locked"]
    assert after["available"] == before["available"]
    assert len(after["orders"]) == len(before["orders"])
    assert after["ledger"] == before["ledger"]


def test_old_list_still_optimal_after_target_change_is_issued(client):
    # Budget binds (5 lots); the target can move without moving the optimum.
    setup_book(client, "500.00", [("AAA", 0, 1000, 100, "1.00")])
    before = state(client)
    token = trial_token(client.post("/trial"))
    old_lots, old_plan = optimum_lots(before["stocks"], before["available"])
    assert old_lots == {"AAA": 5}

    resp = client.post("/targets", data={"code": ["AAA"], "target": ["2000"]})
    assert resp.status_code == 302

    between = state(client)
    # Cash and projected holdings are unchanged; only the target moved.
    assert between["available"] == before["available"]
    assert between["stocks"][0]["projected"] == before["stocks"][0]["projected"]
    new_lots, _ = optimum_lots(between["stocks"], between["available"])
    assert new_lots == old_lots

    issued = client.post("/issue", data={"token": token})
    assert issued.status_code == 302
    after = state(client)
    assert after["locked"] == old_plan.cost
    assert {o["code"]: o["lots_total"] for o in after["orders"]} == old_lots
    assert any(t["status"] == "ISSUED" and t["token"] == token
               for t in after["trials"])


def test_affordable_but_no_longer_optimal_old_list_is_returned(client):
    # Target binds at 5 lots; raising it lets the optimum grow to 8 lots while
    # the old 5-lot list still fits inside the unchanged available cash.
    setup_book(client, "1000.00", [("AAA", 0, 500, 100, "1.00")])
    before = state(client)
    token = trial_token(client.post("/trial"))
    old_lots, old_plan = optimum_lots(before["stocks"], before["available"])
    assert old_lots == {"AAA": 5}

    assert client.post("/targets", data={
        "code": ["AAA"], "target": ["1000"],
    }).status_code == 302
    between = state(client)
    new_lots, new_plan = optimum_lots(between["stocks"], between["available"])
    assert new_lots == {"AAA": 8}
    assert old_plan.cost <= between["available"]  # still affordable
    assert new_plan.cost > old_plan.cost

    resp = client.post("/issue", data={"token": token})
    assert resp.status_code == 409
    page = resp.data.decode()
    assert "最优" in page
    after = state(client)
    assert after["locked"] == 0
    assert after["orders"] == []
    trial = next(t for t in after["trials"] if t["token"] == token)
    assert trial["status"] == "REJECTED"
    assert "最优" in (trial["decision_note"] or "")
    # A fresh trial on the new targets solves to the new optimum and can issue.
    new_token = trial_token(client.post("/trial"))
    assert client.post("/issue", data={"token": new_token}).status_code == 302
    final = state(client)
    assert {o["code"]: o["lots_total"] for o in final["orders"]} == new_lots


def test_target_form_validation_errors(client):
    setup_book(client, "1000.00", [("AAA", 0, 1000, 100, "1.00")])

    for payload, fragment in (
        ({"code": ["AAA"], "target": ["abc"]}, "整数"),
        ({"code": ["AAA"], "target": ["-1"]}, "不能为负"),
        ({"code": [""], "target": ["100"]}, "代码"),
        ({"code": ["ZZZ"], "target": ["100"]}, "不在现有篮子"),
        ({"code": ["AAA", "AAA"], "target": ["100", "200"]}, "重复"),
        ({"code": ["AAA"], "target": [""]}, "不能为空"),
    ):
        resp = client.post("/targets", data=payload)
        assert resp.status_code == 400, fragment
        assert fragment in resp.data.decode()
        untouched = state(client)
        assert untouched["stocks"][0]["target"] == 1000


def test_other_pages_still_trade_while_old_list_waits(client):
    setup_book(client, "1000.00", [
        ("AAA", 0, 1000, 100, "1.00"),
        ("BBB", 0, 1000, 100, "1.00"),
    ])
    first_token = trial_token(client.post("/trial"))
    client.post("/issue", data={"token": first_token})
    pending_token = trial_token(client.post("/trial"))

    # A target adjustment does not disturb active orders or pending lists.
    assert client.post("/targets", data={
        "code": ["AAA", "BBB"], "target": ["1200", "1200"],
    }).status_code == 302
    before = state(client)
    order = before["orders"][0]
    fill = client.post("/fill", data={"order_id": order["id"], "lots": 1})
    assert fill.status_code == 302
    mid = state(client)
    assert mid["cash"] == before["cash"] - order["lot_size"] * order["price_cents"]

    # The waiting list now has stale projected holdings and must be returned.
    resp = client.post("/issue", data={"token": pending_token})
    assert resp.status_code == 409
    assert "预计持股" in resp.data.decode()
    after = state(client)
    assert len(after["orders"]) == len(before["orders"])

    # Cancels keep working too, releasing locked cash.
    target_order = next(o for o in after["orders"] if o["status"] == "ACTIVE")
    assert client.post("/cancel", data={
        "order_id": target_order["id"], "lots": 1,
    }).status_code == 302
    final = state(client)
    assert final["locked"] == after["locked"] - (
        target_order["lot_size"] * target_order["price_cents"]
    )


def test_in_transaction_recheck_blocks_target_when_projected_rises(client, monkeypatch):
    """A fill landing between the two checks must make the whole batch fail."""
    setup_book(client, "1000.00", [("AAA", 0, 1000, 100, "1.00")])
    token = trial_token(client.post("/trial"))
    client.post("/issue", data={"token": token})
    s = state(client)
    order_id = s["orders"][0]["id"]
    # New target equals the current projection, so the snapshot-level check
    # passes; a one-lot fill then pushes the projection above the new target.
    new_target = s["stocks"][0]["projected"]

    from app import db as dbmod
    real_projected = dbmod.projected_holdings
    calls = {"n": 0}

    def jumping_projected(conn):
        calls["n"] += 1
        if calls["n"] == 2:
            # Simulate a fill from another page landing inside the open write
            # transaction: held shares rise by one lot, so projected holdings
            # jump above the new target on this same connection (no nested
            # transaction).  The pending remainder would shrink at the same
            # time, which alone cannot push projected holdings up.
            conn.execute(
                "UPDATE stocks SET held = held + 100 WHERE code = 'AAA'"
            )
        return real_projected(conn)

    monkeypatch.setattr(dbmod, "projected_holdings", jumping_projected)
    resp = client.post("/targets", data={"code": ["AAA"], "target": [str(new_target)]})
    assert resp.status_code == 400
    assert "核实期间" in resp.data.decode()
    monkeypatch.undo()

    after = state(client)
    stock = next(r for r in after["stocks"] if r["code"] == "AAA")
    assert stock["target"] == 1000  # batch rolled back, target untouched
    assert stock["held"] == 0       # simulated fill rolled back with the batch
    order = next(o for o in after["orders"] if o["id"] == order_id)
    assert order["lots_remaining"] == s["orders"][0]["lots_remaining"]


def test_trial_after_target_update_follows_new_targets(client):
    setup_book(client, "1000.00", [("AAA", 0, 500, 100, "1.00")])
    assert client.post("/targets", data={
        "code": ["AAA"], "target": ["1000"],
    }).status_code == 302
    s = state(client)
    token = trial_token(client.post("/trial"))
    lots, plan = optimum_lots(s["stocks"], s["available"])
    assert lots == {"AAA": 8}
    assert client.post("/issue", data={"token": token}).status_code == 302
    after = state(client)
    assert {o["code"]: o["lots_total"] for o in after["orders"]} == lots
    assert after["locked"] == plan.cost
