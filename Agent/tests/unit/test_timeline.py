from itertools import product
from random import Random

import pytest

from Agent.domain.itinerary.timeline import Slot, clock, solve


def test_exact_against_independent_enumeration():
    rng = Random(65)
    feasible = 0
    for _ in range(500):
        slots = [Slot(rng.randint(1, 3), rng.randrange(5), rng.randint(5, 10),
                      rng.randrange(2), rng.choice([None, rng.randrange(10)]),
                      rng.choice([None, None, None, rng.randrange(10)]))
                 for _ in range(rng.randint(1, 4))]
        choices = [[t for t in range(10)
                    if t >= s.earliest and t + s.minutes <= s.finish_by
                    and (s.fixed is None or t == s.fixed)] for s in slots]
        valid = [ts for ts in product(*choices)
                 if all((ts[i-1] + slots[i-1].minutes if i else 0) + s.gap_before <= ts[i]
                        for i, s in enumerate(slots))]
        result = solve(slots)
        assert result["feasible"] == bool(valid)
        if not valid:
            assert result["conflict"]["shortfall_minutes"] > 0
            continue
        feasible += 1

        def score(ts):
            distances = [abs(s.preferred - t) for s, t in zip(slots, ts)
                         if s.preferred is not None and t != s.preferred]
            return len(distances), sum(distances), ts

        best = min(valid, key=score)
        for i, row in enumerate(result["timeline"]):
            assert row["start"] == clock(best[i])
            assert row["end"] == clock(best[i] + slots[i].minutes)
            assert row["latest"] == clock(max(ts[i] for ts in valid))
            assert row["earliest"] == clock(min(ts[i] for ts in valid))
    assert 100 < feasible < 400


def test_day_boundary_and_bounds():
    assert solve([Slot(1, fixed=1439)])["timeline"][0]["end"] == "24:00"
    assert solve([Slot(1440), Slot(1)])["conflict"]["shortfall_minutes"] == 1
    for rows in [[], [Slot(1)] * 101, [Slot(-1)], [Slot(1, fixed=1440)]]:
        with pytest.raises(ValueError):
            solve(rows)
