"""Exactness and edge-case tests for the lot search."""

import itertools
import random

import pytest

from app.planner import (
    MAX_LOTS_PER_BATCH,
    Reject,
    StockSpec,
    max_lots_for,
    search_lots,
)


def brute_force(specs, budget):
    best = None
    for combo in itertools.product(*[range(s.max_lots + 1) for s in specs]):
        cost = sum(s.lot_size * s.price * c for s, c in zip(specs, combo))
        if cost > budget:
            continue
        obj = sum(
            (max(0, s.target - s.held - c * s.lot_size) * s.price) ** 2
            for s, c in zip(specs, combo)
        )
        key = (obj, cost, combo)
        if best is None or key < best:
            best = key
    if best is None:
        return None
    return {"objective": best[0], "cost": best[1], "lots": best[2]}


def as_specs(rows):
    return [
        StockSpec(code, held, target, lot, price, max_lots_for(held, target, lot))
        for code, held, target, lot, price in rows
    ]


def check_plan(specs, budget, result):
    assert result.cost <= budget
    assert sum(result.lots) > 0 or result.cost == 0
    for spec, lots in zip(specs, result.lots):
        assert 0 <= lots <= spec.max_lots
        assert spec.held + lots * spec.lot_size <= spec.target


def test_matches_brute_force_random():
    rng = random.Random(20261201)
    for _ in range(120):
        n = rng.randint(1, 5)
        rows = []
        for i in range(n):
            lot = rng.choice([1, 10, 100])
            price = rng.randint(1, 4000)
            held = rng.randint(0, 20) * lot
            target = held + rng.randint(0, 10) * lot
            rows.append((f"S{i}", held, target, lot, price))
        specs = as_specs(rows)
        budget = rng.choice([0, rng.randint(0, 200_000), rng.randint(0, 5_000_000)])
        result = search_lots(specs, budget)
        expected = brute_force(specs, budget)
        check_plan(specs, budget, result)
        if expected is None:
            assert result.cost == 0
            continue
        assert result.residual_value == expected["objective"]
        assert result.cost == expected["cost"]
        assert tuple(result.lots) == expected["lots"]


def test_never_buys_past_target_and_caps_at_eight_lots():
    specs = as_specs([
        ("A", 900, 1000, 100, 1000),   # one lot missing
        ("B", 0, 2000, 100, 1000),     # 20 lots missing, batch cap 8
        ("C", 500, 500, 100, 1000),    # done
    ])
    result = search_lots(specs, 10**9)
    assert result.lots == (1, 8, 0)
    assert result.residual_value == (2000 - 800) ** 2 * 1000**2
    assert result.cost == 900 * 1000


def test_budget_too_small_returns_empty_list():
    specs = as_specs([("A", 0, 100, 100, 1000)])
    result = search_lots(specs, 99_999)
    assert result.lots == (0,)
    assert result.cost == 0
    assert result.residual_value == 100_000**2


def test_square_objective_concentrates_on_the_deepest_gap():
    # Both gaps are in whole lots.  The squared objective values each extra
    # share at the *remaining* gap, so with a tight budget it is correct to
    # keep feeding the still-deep stock B rather than finish small A first.
    specs = as_specs([
        ("A", 0, 400, 100, 1000),
        ("B", 0, 1000, 100, 1000),
    ])
    result = search_lots(specs, 700_000)
    # (1, 6) and (0, 7) tie on objective and cost; the tie-break picks the
    # lexicographically smaller lot vector.
    assert result.lots == (0, 7)
    assert result.cost == 700_000
    assert result.residual_value == 400_000**2 + 300_000**2


def test_zero_budget_and_no_stocks():
    assert search_lots([], 0).lots == ()
    assert search_lots([], 123).cost == 0
    specs = as_specs([("A", 0, 100, 100, 1000)])
    result = search_lots(specs, 0)
    assert result.lots == (0,)


def test_rejects_negative_budget():
    with pytest.raises(Reject):
        search_lots(as_specs([("A", 0, 100, 100, 1000)]), -1)


def test_tie_break_is_lexicographic_in_input_order():
    specs = as_specs([("A", 0, 100, 100, 1000), ("B", 0, 100, 100, 1000)])
    two = search_lots(specs, 100_000)
    assert two.lots == (0, 1)
    assert two.residual_value == 100_000**2
    reversed_specs = list(reversed(specs))
    flipped = search_lots(reversed_specs, 100_000)
    # The rule is positional: the first positive lot goes as late as possible,
    # so with the basket listed B, A the solver buys A.
    assert flipped.lots == (0, 1)


def test_rejects_more_than_eight_lots_in_spec():
    with pytest.raises(Reject):
        search_lots([StockSpec("A", 0, 2000, 100, 1000, 9)], 10**9)


def test_twelve_stock_worst_case_is_fast():
    import time

    specs = [
        StockSpec(f"S{i:02d}", 0, 1000, 100, 20_000 + i * 137, MAX_LOTS_PER_BATCH)
        for i in range(12)
    ]
    started = time.time()
    result = search_lots(specs, 10**12)
    assert time.time() - started < 30
    assert result.lots == (8,) * 12
