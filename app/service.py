"""Domain logic for the end-of-day index-fund top-up drill."""

from __future__ import annotations

import hashlib
import json
import secrets

from . import db
from .planner import (
    MAX_LOTS_PER_BATCH,
    Reject,
    StockSpec,
    build_plan,
    max_lots_for,
    search_lots,
    validate_stock,
)


def money(cents):
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def state(conn):
    with db.snapshot(conn):
        stocks = db.load_stocks(conn)
        cash = db.load_cash(conn)
        locked = db.locked_cents(conn)
        pending = db.pending_shares(conn)
        active_by_code = {
            s["code"]: db.active_orders(conn, s["code"]) for s in stocks
        }
    rows = []
    for s in stocks:
        active = active_by_code[s["code"]]
        pending_shares = pending.get(s["code"], 0)
        projected = s["held"] + pending_shares
        rows.append({
            "code": s["code"],
            "held": s["held"],
            "target": s["target"],
            "lot_size": s["lot_size"],
            "price_cents": s["price_cents"],
            "projected": projected,
            "max_lots": max_lots_for(projected, s["target"], s["lot_size"]),
            "pending_shares": pending_shares,
            "pending_lots": sum(o["lots_remaining"] for o in active),
            "pending_value": sum(
                o["lots_remaining"] * o["lot_size"] * o["price_cents"] for o in active
            ),
            "gap_value": max(0, s["target"] - projected) * s["price_cents"],
        })
    orders = [dict(r) for r in conn.execute(
        "SELECT * FROM orders ORDER BY id DESC LIMIT 40"
    ).fetchall()]
    ledger = [dict(r) for r in conn.execute(
        "SELECT * FROM ledger ORDER BY id DESC LIMIT 60"
    ).fetchall()]
    trials = [dict(r) for r in conn.execute(
        "SELECT token, status, available_cents, cost_cents, created_at, decided_at,"
        " decision_note FROM trials ORDER BY created_at DESC, rowid DESC LIMIT 20"
    ).fetchall()]
    return {
        "cash": cash,
        "locked": locked,
        "available": cash - locked,
        "stocks": rows,
        "orders": orders,
        "ledger": ledger,
        "trials": trials,
    }


def configure_book(conn, cash_text, columns):
    """Replace the drill book from the setup form; trades are wiped with it."""
    cash = _parse_money(cash_text, "初始现金")
    if cash < 0:
        raise Reject("初始现金不能为负")
    codes, helds, targets, lots, prices = columns
    width = max(len(codes), len(helds), len(targets), len(lots), len(prices))
    rows = []
    seen = set()
    for i in range(width):
        code = codes[i].strip() if i < len(codes) else ""
        if not code:
            continue
        if code in seen:
            raise Reject(f"{code}: 股票代码重复")
        seen.add(code)
        try:
            held = int(helds[i] or 0)
            target = int(targets[i])
            lot_size = int(lots[i])
            price = _parse_money(prices[i], f"{code} 股价")
        except (IndexError, ValueError):
            raise Reject(f"{code}: 持股数、目标股数、每手股数必须为整数，股价用元")
        spec = validate_stock(code, held, target, lot_size, price)
        rows.append({
            "code": spec.code, "held": spec.held, "target": spec.target,
            "lot_size": spec.lot_size, "price_cents": spec.price,
        })
    if not rows:
        raise Reject("至少填写一只股票")
    if len(rows) > 12:
        raise Reject("最多 12 只股票")
    db.replace_all(conn, cash, rows)


def reset_demo(conn):
    db.reset_demo(conn)


def update_targets(conn, codes, targets):
    """Batch-update tracking targets of the existing basket, keeping the book.

    The whole batch is rejected if any new target is below the sum of the
    shares currently held and the shares on active remainder orders for that
    stock; in that case no target is changed.  Cash, orders and the ledger are
    untouched, so pending trial lists can be re-checked afterwards.
    """
    if not codes:
        raise Reject("请至少提交一只股票的新目标")
    if len(codes) != len(targets):
        raise Reject("提交的代码与目标数量不一致")
    if len(set(codes)) != len(codes):
        raise Reject("提交的股票代码有重复，请整批核对后重试")

    parsed = []
    for code, text in zip(codes, targets):
        code = str(code).strip()
        text = str(text).strip()
        if not code:
            raise Reject("股票代码不能为空")
        if not text:
            raise Reject(f"{code}: 新目标股数不能为空")
        try:
            new_target = int(text)
        except ValueError:
            raise Reject(f"{code}: 新目标股数必须是整数")
        if new_target < 0:
            raise Reject(f"{code}: 新目标股数不能为负")
        parsed.append((code, new_target))

    with db.snapshot(conn):
        stocks = {s["code"]: s for s in db.load_stocks(conn)}
        projected = db.projected_holdings(conn)

    unknown = [code for code, _ in parsed if code not in stocks]
    if unknown:
        raise Reject("以下股票不在现有篮子里：" + "、".join(unknown))

    below = [
        f"{code}（新目标 {new_target}，现持加余单 {projected[code]} 股）"
        for code, new_target in parsed
        if new_target < projected[code]
    ]
    if below:
        raise Reject("新目标低于该股现持与余单股数之和：" + "、".join(below)
                     + "，整批未改")

    with db.transaction(conn):
        # Re-check inside the write transaction: fills/cancels on other pages
        # may have changed the projected holdings while the form was open.
        recheck = db.projected_holdings(conn)
        for code, new_target in parsed:
            if new_target < recheck.get(code, 0):
                raise Reject(
                    f"{code}: 核实期间预计持股变为 {recheck[code]} 股，"
                    "新目标已不够，整批未改"
                )
        for code, new_target in parsed:
            conn.execute(
                "UPDATE stocks SET target = ? WHERE code = ?",
                (new_target, code),
            )
    return {code: new_target for code, new_target in parsed}


def _optimal_plan_now(conn):
    """Re-solve the basket on a fresh read view (no cash is locked).

    Returns ``(specs, plan)`` against the targets and projected holdings
    currently on the book; this is both the trial-time solver and the
    reference calculation for the lock-time optimality re-check of lists
    waiting to be issued.
    """
    with db.snapshot(conn):
        cash = db.load_cash(conn)
        locked = db.locked_cents(conn)
        projected = db.projected_holdings(conn)
        stocks = db.load_stocks(conn)

    specs = []
    for s in stocks:
        held = projected.get(s["code"], s["held"])
        if held > s["target"]:
            raise Reject(f"{s['code']}: 预计持股已超过目标股数，请先处理现有委托")
        specs.append(StockSpec(
            s["code"], held, s["target"], s["lot_size"], s["price_cents"],
            max_lots_for(held, s["target"], s["lot_size"]),
        ))
    plan = build_plan(specs, cash, locked)
    return specs, plan


def _parse_money(text, label):
    text = str(text).strip()
    if not text:
        raise Reject(f"{label}不能为空")
    sign = 1
    if text.startswith("-"):
        sign = -1
        text = text[1:]
    if text.count(".") > 1:
        raise Reject(f"{label}格式不对，应为元，最多两位小数")
    whole, _, fraction = text.partition(".")
    fraction = (fraction + "00")[:2]
    if not whole.isdigit() or not fraction.isdigit():
        raise Reject(f"{label}格式不对，应为元，最多两位小数")
    if len(text.partition(".")[2]) > 2:
        raise Reject(f"{label}最多两位小数")
    return sign * (int(whole) * 100 + int(fraction))


def create_trial(conn):
    """Stage a topped-up basket.  Nothing is locked until the list is issued."""
    specs, plan = _optimal_plan_now(conn)
    with db.snapshot(conn):
        cash = db.load_cash(conn)
        locked = db.locked_cents(conn)
        available = cash - locked
        projected = db.projected_holdings(conn)

    lots = {spec.code: count for spec, count in zip(specs, plan.lots) if count > 0}
    token = secrets.token_urlsafe(18)
    created = db.now_iso()
    trial = {
        "token": token,
        "available_cents": available,
        "projected": projected,
        "lots": lots,
        "cost_cents": plan.cost,
        "budget_cents": plan.budget,
        "residual_cents": plan.residual_value,
        "gap_before_cents": plan.gap_before,
        "status": "PENDING",
        "created_at": created,
    }
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO trials (token, status, available_cents, projected_json,"
            " lots_json, cost_cents, created_at) VALUES (?, 'PENDING', ?, ?, ?, ?, ?)",
            (token, available, db.snapshot_json(projected),
             db.snapshot_json(lots), plan.cost, created),
        )
    return trial


def _signature(lots):
    """Fingerprint of a list (code -> lots).  A list is issued at most once."""
    basis = {code: int(lots[code]) for code in sorted(lots)}
    return hashlib.sha256(db.snapshot_json(basis).encode("utf-8")).hexdigest()


def _record_rejection(conn, token, message):
    """Persist why a list was returned.  Runs after the main txn rolled back."""
    with db.transaction(conn):
        row = conn.execute(
            "SELECT status FROM trials WHERE token = ?", (token,)
        ).fetchone()
        if row is None:
            return
        if row["status"] == "PENDING":
            conn.execute(
                "UPDATE trials SET status = 'REJECTED', decided_at = ?, decision_note = ?"
                " WHERE token = ? AND status = 'PENDING'",
                (db.now_iso(), message, token),
            )
        elif row["status"] == "ISSUED":
            conn.execute(
                "UPDATE trials SET decision_note = ? WHERE token = ?",
                (f"{message}（该清单已发单，账面不变）", token),
            )


def issue_trial(conn, token):
    """Confirm one trial atomically: check, lock, create orders — or nothing."""
    try:
        with db.transaction(conn):
            return _issue_in_txn(conn, token)
    except Reject as exc:
        _record_rejection(conn, token, str(exc))
        raise


def _issue_in_txn(conn, token):
    trial = conn.execute("SELECT * FROM trials WHERE token = ?", (token,)).fetchone()
    if trial is None:
        raise Reject("试算不存在")

    if trial["status"] == "REJECTED":
        raise Reject("该清单已退回，不能再发单")
    if trial["status"] == "ISSUED":
        raise Reject("同一清单最多发一次，该清单已发单")

    stored_projected = {
        c: int(v) for c, v in json.loads(trial["projected_json"]).items()
    }
    stored_lots = {c: int(v) for c, v in json.loads(trial["lots_json"]).items()}

    # Staleness gates first: a list built on a changed book is reported as
    # returned even when the changed book would also make it empty.
    cash = db.load_cash(conn)
    available = cash - db.locked_cents(conn)
    if available != trial["available_cents"]:
        raise Reject(
            f"可用现金与试算时不同（试算 {money(trial['available_cents'])} 元，"
            f"现在 {money(available)} 元），整张清单已退回"
        )
    projected_now = db.projected_holdings(conn)
    changed = sorted(
        code for code in set(stored_projected) | set(projected_now)
        if stored_projected.get(code) != projected_now.get(code)
    )
    if changed:
        raise Reject(
            "预计持股与试算时不同（" + "、".join(changed[:5]) + "），整张清单已退回"
        )

    # Optimality re-check at lock time.  When available cash and projected
    # holdings are unchanged, a tracking-target adjustment is the only thing
    # that can move the optimum: re-solve with the current targets and the
    # original tie rules, and only keep the old list if it is still the exact
    # optimum.  The solve runs inside the IMMEDIATE transaction, so the book
    # and targets it reads are exactly the ones the lock is booked against.
    fresh_specs = []
    for s in db.load_stocks(conn):
        held = projected_now.get(s["code"], s["held"])
        if held > s["target"]:
            raise Reject(f"{s['code']}: 预计持股已超过目标股数，整张清单已退回")
        fresh_specs.append(StockSpec(
            s["code"], held, s["target"], s["lot_size"], s["price_cents"],
            max_lots_for(held, s["target"], s["lot_size"]),
        ))
    fresh_plan = search_lots(fresh_specs, available)
    optimal_lots = {
        spec.code: count for spec, count in zip(fresh_specs, fresh_plan.lots)
        if count > 0
    }
    if optimal_lots != stored_lots:
        old_desc = "、".join(f"{c} {v} 手" for c, v in sorted(stored_lots.items()))
        if optimal_lots:
            new_desc = "、".join(
                f"{c} {v} 手" for c, v in sorted(optimal_lots.items())
            )
        else:
            new_desc = "空清单"
        raise Reject(
            "按当前跟踪目标与原同分规则核实，旧清单（" + old_desc
            + "）已不是最优清单（当前最优：" + new_desc
            + "），整张清单已退回；账面保持原样"
        )

    if not stored_lots or any(lots <= 0 for lots in stored_lots.values()):
        raise Reject("清单为空，不能发单")

    signature = _signature(stored_lots)
    if conn.execute(
        "SELECT 1 FROM issued_lists WHERE signature = ?", (signature,)
    ).fetchone():
        raise Reject("同一清单最多发一次，该清单已发单")

    prepared = []
    cost = 0
    for code in sorted(stored_lots):
        lots = stored_lots[code]
        s = conn.execute("SELECT * FROM stocks WHERE code = ?", (code,)).fetchone()
        if s is None:
            raise Reject(f"{code} 已不在股票清单，整张清单已退回")
        if lots > MAX_LOTS_PER_BATCH:
            raise Reject(f"{code} 每批最多 8 手，整张清单已退回")
        if projected_now[code] + lots * s["lot_size"] > s["target"]:
            raise Reject(f"{code} 买入后会超过目标，整张清单已退回")
        amount = lots * s["lot_size"] * s["price_cents"]
        cost += amount
        prepared.append((s, lots, amount))

    if cost > available:
        raise Reject("可用现金不足以覆盖清单，整张清单已退回")

    for s, lots, amount in prepared:
        cur = conn.execute(
            "INSERT INTO orders (code, lots_total, lots_remaining, lot_size,"
            " price_cents, status, trial_token, created_at)"
            " VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?)",
            (s["code"], lots, lots, s["lot_size"], s["price_cents"], token,
             db.now_iso()),
        )
        db.add_ledger(conn, "LOCK", s["code"], cur.lastrowid, lots, 0, amount, cash,
                      f"{lots} 手委托锁定 {money(amount)} 元")
    conn.execute(
        "UPDATE trials SET status = 'ISSUED', decided_at = ?, decision_note = ?"
        " WHERE token = ?", (db.now_iso(), "已发单", token),
    )
    conn.execute(
        "INSERT INTO issued_lists (signature, trial_token, created_at)"
        " VALUES (?, ?, ?)", (signature, token, db.now_iso()),
    )
    return {"cost_cents": cost}


def fill_order(conn, order_id, lots):
    if not isinstance(lots, int) or isinstance(lots, bool) or lots <= 0:
        raise Reject("成交手数必须是正整数")
    with db.transaction(conn):
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise Reject("委托不存在")
        if order["status"] != "ACTIVE":
            raise Reject("该委托已结束，不能成交")
        if lots > order["lots_remaining"]:
            raise Reject("成交手数超过余单，请先撤余单或减少手数")
        s = conn.execute(
            "SELECT * FROM stocks WHERE code = ?", (order["code"],)
        ).fetchone()
        acquired = lots * order["lot_size"]
        if s["held"] + acquired > s["target"]:
            raise Reject(f"{order['code']} 成交后会超过目标股数，拒绝成交")
        amount = acquired * order["price_cents"]
        cash = db.load_cash(conn)
        if cash < amount:
            raise Reject("账上现金不足，无法成交")
        new_remaining = order["lots_remaining"] - lots

        conn.execute("UPDATE account SET cash_cents = cash_cents - ? WHERE id = 1",
                     (amount,))
        conn.execute("UPDATE stocks SET held = held + ? WHERE code = ?",
                     (acquired, order["code"]))
        if new_remaining == 0:
            conn.execute(
                "UPDATE orders SET lots_remaining = 0, status = 'FILLED' WHERE id = ?",
                (order_id,),
            )
        else:
            conn.execute("UPDATE orders SET lots_remaining = ? WHERE id = ?",
                         (new_remaining, order_id))
        db.add_ledger(conn, "FILL", order["code"], order_id, lots, -amount, -amount,
                      cash - amount,
                      f"{lots} 手成交，按固定价扣款 {money(amount)} 元并增持 {acquired} 股")
    return {"lots": lots, "code": order["code"], "amount_cents": amount}


def cancel_order(conn, order_id, lots=None):
    with db.transaction(conn):
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise Reject("委托不存在")
        if order["status"] != "ACTIVE":
            raise Reject("该委托已结束，不能撤余单")
        remaining = order["lots_remaining"]
        if lots is None:
            lots = remaining
        if not isinstance(lots, int) or isinstance(lots, bool) or lots <= 0:
            raise Reject("撤单手数必须是正整数")
        if lots > remaining:
            raise Reject("撤单手数超过余单")
        released = lots * order["lot_size"] * order["price_cents"]
        new_remaining = remaining - lots
        if new_remaining == 0:
            conn.execute(
                "UPDATE orders SET lots_remaining = 0, status = 'CANCELLED' WHERE id = ?",
                (order_id,),
            )
        else:
            conn.execute("UPDATE orders SET lots_remaining = ? WHERE id = ?",
                         (new_remaining, order_id))
        db.add_ledger(conn, "CANCEL", order["code"], order_id, lots, 0, -released,
                      db.load_cash(conn),
                      f"撤 {lots} 手余单，释放锁款 {money(released)} 元")
    return {"lots": lots, "code": order["code"], "released_cents": released}
