"""Core arithmetic and the combination search for the end-of-day top-up drill.

Money is always an integer number of cents; share counts are integers.
The search is exact (meet in the middle): for every candidate list of lots
it minimises ``sum(max(0, target - projected - lots*lot_size)^2 * price^2)``
over the stocks, subject to an integer-cent cash budget.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass

MAX_LOTS_PER_BATCH = 8


class Reject(Exception):
    """A request that must be refused; the message is shown to the trader."""


@dataclass(frozen=True)
class StockSpec:
    code: str
    held: int          # shares projected before this batch (book + pending)
    target: int        # goal after this settlement
    lot_size: int      # shares per lot
    price: int         # fixed price in cents per share
    max_lots: int      # lots this batch may still buy (<= 8, never past target)


@dataclass(frozen=True)
class PlanResult:
    lots: tuple[int, ...]        # one entry per stock, same order as input
    budget: int                  # cents available for the plan
    cost: int                    # cents the plan will spend
    residual_value: int          # squared money gap left after the plan
    gap_before: int              # squared money gap before the plan


def validate_stock(code, held, target, lot_size, price):
    code = str(code).strip()
    if not code:
        raise Reject("股票代码不能为空")
    if len(code) > 20:
        raise Reject(f"{code}: 股票代码过长")
    for name, value in (("持股数", held), ("目标股数", target)):
        if not isinstance(value, int) or isinstance(value, bool):
            raise Reject(f"{code}: {name}必须是整数")
        if value < 0:
            raise Reject(f"{code}: {name}不能为负")
    if not isinstance(lot_size, int) or isinstance(lot_size, bool) or lot_size <= 0:
        raise Reject(f"{code}: 每手股数必须是正整数")
    if not isinstance(price, int) or isinstance(price, bool) or price <= 0:
        raise Reject(f"{code}: 固定股价必须为正整数分")
    if target < held:
        raise Reject(f"{code}: 目标股数不能低于当前持股数")
    return StockSpec(code, held, target, lot_size, price, 0)


def max_lots_for(held, target, lot_size):
    """Whole lots this batch may buy: missing lots capped at 8, at least 0."""
    missing = max(0, target - held)
    return min(MAX_LOTS_PER_BATCH, missing // lot_size)


def _objective(stocks, lots):
    total = 0
    for spec, count in zip(stocks, lots):
        gap_shares = spec.target - spec.held - count * spec.lot_size
        if gap_shares > 0:
            total += (gap_shares * spec.price) ** 2
    return total


def _cost(stocks, lots):
    return sum(spec.lot_size * spec.price * count for spec, count in zip(stocks, lots))


def search_lots(stocks, budget):
    """Find the lot list minimising the squared money gap within ``budget``.

    ``max_lots`` must already respect the 8-lot ceiling and the target.
    Ties prefer the cheaper list, then the lexicographically smaller lot
    vector in the input stock order; the result is therefore deterministic.
    """
    if not isinstance(budget, int) or isinstance(budget, bool) or budget < 0:
        raise Reject("预算必须是非负整数分")
    if not stocks:
        return PlanResult((), budget, 0, 0, 0)
    for s in stocks:
        if s.max_lots < 0 or s.max_lots > MAX_LOTS_PER_BATCH:
            raise Reject(f"{s.code}: 每批手数上限必须在 0 到 8 之间")
        if s.held + s.max_lots * s.lot_size > s.target:
            raise Reject(f"{s.code}: 手数上限会超过目标股数")

    opts = []
    for s in stocks:
        rows = []
        for lots in range(s.max_lots + 1):
            remaining = s.target - s.held - lots * s.lot_size
            gap_value = max(0, remaining) * s.price
            rows.append((lots, lots * s.lot_size * s.price, gap_value * gap_value))
        opts.append(rows)

    n = len(stocks)
    order = sorted(range(n), key=lambda i: (len(opts[i]), i), reverse=True)
    group_a, group_b = [], []
    size_a = size_b = 1
    for i in order:
        if size_a <= size_b:
            group_a.append(i)
            size_a *= len(opts[i])
        else:
            group_b.append(i)
            size_b *= len(opts[i])
    if not group_b:
        group_b.append(group_a.pop())
    group_a.sort()
    group_b.sort()

    # Lot values are 0..8, so one decimal digit per stock.  Each stock keeps
    # the digit position of its original index, which makes the numeric code
    # order equal to lexicographic order of the lot vector by stock order.
    weights = [10 ** (n - 1 - i) for i in range(n)]

    def enumerate_group(group):
        out = []
        m = len(group)

        def walk(k, cost, objective, code):
            if k == m:
                out.append((cost, objective, code))
                return
            pos = group[k]
            weight = weights[pos]
            for lots, cost_i, obj_i in opts[pos]:
                walk(k + 1, cost + cost_i, objective + obj_i, code + lots * weight)

        walk(0, 0, 0, 0)
        return out

    right = enumerate_group(group_b)
    right.sort(key=lambda row: (row[0], row[1], row[2]))
    right_costs = [row[0] for row in right]

    # For each cost-sorted prefix of the right group, keep the row with the
    # smallest objective (ties: cheaper cost, then smaller lot code).
    pref_obj, pref_cost, pref_code = [], [], []
    best = None
    for cost, obj, code in right:
        if best is None or (obj, cost, code) < best:
            best = (obj, cost, code)
        pref_obj.append(best[0])
        pref_cost.append(best[1])
        pref_code.append(best[2])

    chosen = None
    for cost_l, obj_l, code_l in enumerate_group(group_a):
        limit = budget - cost_l
        if limit < 0:
            continue
        j = bisect_right(right_costs, limit) - 1
        if j < 0:
            continue
        candidate = (
            obj_l + pref_obj[j],
            cost_l + pref_cost[j],
            code_l + pref_code[j],
        )
        if chosen is None or candidate < chosen:
            chosen = candidate

    if chosen is None:
        lots = tuple(0 for _ in stocks)
        return PlanResult(lots, budget, 0, _objective(stocks, lots),
                          _objective(stocks, lots))

    _, cost, code = chosen
    lots = tuple((code // weights[i]) % 10 for i in range(n))
    assert cost == _cost(stocks, lots), "搜索成本与清单不一致"
    return PlanResult(lots, budget, cost, _objective(stocks, lots),
                      _objective(stocks, tuple(0 for _ in stocks)))


def build_plan(stocks, cash, locked):
    """Plan for the whole basket using ``cash - locked`` as the budget."""
    budget = cash - locked
    if budget < 0:
        raise Reject("账上现金低于余单锁款，预算为负")
    return search_lots(stocks, budget)


