"""Infer complete daily attack histories. Guesses never generate return-time notices."""

from collections import Counter
from functools import lru_cache
from typing import NamedTuple


def carry_seconds(hp, damage, start_time, battle_time):
    """Only call for a normal kill. A missing HP snapshot need not hide a fast kill."""
    if (start_time != 90 or not isinstance(battle_time, int)
            or not 0 <= battle_time <= start_time):
        return 0
    if isinstance(hp, int) and isinstance(damage, int) and 0 < hp <= damage:
        # ceil(110 - elapsed * hp / raw), as in pcr_calculator_plus.
        return min(90, 110 - battle_time * hp // damage)
    # 0 < hp/raw <= 1. Do not infer from a missing/zero duration or inconsistent HP.
    if 0 < battle_time <= 20 and not hp and isinstance(damage, int) and damage > 0:
        return 90
    return 0


def _matches(tail, seconds):
    known = carry_seconds(tail.boss_hp, tail.raw_damage, 90, tail.battle_time)
    if known:
        return known == seconds
    # Without a cap, only a lower bound is known (e.g. a 50s kill cannot give 26s).
    elapsed = tail.battle_time
    if not tail.boss_hp and isinstance(elapsed, int) and 0 < elapsed <= 90:
        return seconds >= min(90, 110 - elapsed)
    return True


def _team(record):
    units = {getattr(record, f'unit{i}', 0) for i in range(1, 6)}
    units = {unit for unit in units if unit and unit > 0}
    if len(units) < 5:
        try:
            saved = {int(x) for x in (record.own_units or '').split(',') if x}
        except (ValueError, AttributeError):
            saved = set()
        if len(saved | units) <= 5:
            units.update(x for x in saved if x > 0)
    return units


def _compatible(teams, origins):
    """Can every battle borrow at most one unit across the entire day?

    Each normal start and its carry share one slot. An account's own copy of a
    unit can be used within one slot. All appearances in other slots must be
    rentals. Each mask uses one bit per battle, so there are at most 64 masks.
    """
    appearances = {}
    for i, (team, slot) in enumerate(zip(teams, origins)):
        for unit in team:
            slots = appearances.setdefault(unit, {})
            slots[slot] = slots.get(slot, 0) | (1 << i)
    masks = {0}
    for slots in appearances.values():
        if len(slots) == 1:
            continue
        # Slots are disjoint. Try each possible owner slot for this unit.
        all_bits = sum(slots.values())
        rentals = [all_bits ^ own for own in slots.values()]
        masks = {mask | rent for mask in masks for rent in rentals if not mask & rent}
        if not masks:
            return False
    return True


class _Path(NamedTuple):
    flags: tuple       # 0 full, 1 normal kill, .5 carry (even if it killed)
    origins: tuple     # index of the normal start for each battle
    pending: tuple     # indices of unspent tails


def _paths(rows, teams):
    """At most three starts and three consumptions. No synthetic tokens."""
    def visit(i, starts, path):
        flags, origins, pending = path
        if i == len(rows):
            if _compatible(teams, origins):
                yield path
            return
        row = rows[i]
        start = row.remain_time
        manual = row.knife_source == 'manual'
        if start == 90 and starts < 3 and not (manual and row.flag == .5):
            flag = row.flag if manual else (1 if row.kill_confirmed else 0)
            stock = pending + (i,) if flag == 1 else pending
            yield from visit(i + 1, starts + 1, _Path(flags + (flag,), origins + (i,), stock))
        if not manual or row.flag == .5:
            for j, source in enumerate(pending):
                if _matches(rows[source], start):
                    stock = pending[:j] + pending[j+1:]
                    yield from visit(i + 1, starts, _Path(flags + (.5,), origins + (source,), stock))

    yield from visit(0, 0, _Path((), (), ()))


def _preference(path, rows, teams, seconds):
    """Rank feasible histories only. Never use last run's inferred flags as evidence."""
    reuse = exact = policy = 0
    for i, source in enumerate(path.origins):
        row = rows[i]
        spent = source != i
        if spent:
            shared = len(teams[i] & teams[source])
            # Two overlaps can be reciprocal rentals. Prefer reuse, don't force it.
            reuse += max(0, shared - 1)
            exact += bool(seconds[source])
        if row.knife_source == 'policy':
            stage = getattr(row, 'battle_stage', '')
            prefer_spend = stage == 'D' or not row.kill_confirmed
            policy += int(spent == prefer_spend)
    # Outside the optional policy, retain the normal-start interpretation when
    # evidence is tied. Prefer earlier starts for reproducible display on retries.
    normal = tuple(int(i == source) for i, source in enumerate(path.origins))
    return reuse, policy, sum(normal), exact, normal


class DayPlan(NamedTuple):
    flags: tuple
    returns: tuple
    remaining: list
    estimate: dict


class _Evidence(NamedTuple):
    remain_time: int
    battle_time: int
    boss_hp: int
    raw_damage: int
    kill_confirmed: bool
    knife_source: str
    flag: float
    battle_stage: str
    team: frozenset


def plan_day(records):
    """One feasible display path, with seconds and stock bounds from ALL paths.

    Input must be one account's game day in chronological order. None means
    incomplete or conflicting evidence. Estimates must not trigger a notice.
    """
    rows = list(records)
    if len(rows) > 6 or any(not isinstance(r.remain_time, int) or not 0 < r.remain_time <= 90
                            for r in rows):
        return None
    if any(a.time >= b.time for a, b in zip(rows, rows[1:])):
        return None
    # Cache the ordered evidence, never ORM objects or previously inferred flags.
    # A late attack, HP correction, manual override or team change gets a new key.
    evidence = tuple(_Evidence(
        r.remain_time, r.battle_time, r.boss_hp, r.raw_damage, r.kill_confirmed,
        r.knife_source, r.flag if r.knife_source == 'manual' else 0,
        getattr(r, 'battle_stage', ''), frozenset(_team(r)),
    ) for r in rows)
    plan = _plan_day(evidence)
    if plan is None:
        return None
    # Do not share mutable results with callers.
    return DayPlan(plan.flags, plan.returns, plan.remaining.copy(), plan.estimate.copy())


@lru_cache(maxsize=512)
def _plan_day(rows):
    teams = [row.team for row in rows]
    paths = list(_paths(rows, teams))
    if not paths:
        return None
    seconds = [carry_seconds(r.boss_hp, r.raw_damage, r.remain_time, r.battle_time)
               for r in rows]
    best = max(paths, key=lambda p: _preference(p, rows, teams, seconds))
    returns = []
    for i in range(len(rows)):
        if not all(p.flags[i] == 1 for p in paths):
            returns.append(0)
            continue
        # An observed start can resolve unknown seconds only if every path
        # consumed THIS tail for the same duration.
        observed = {next((rows[j].remain_time for j, src in enumerate(p.origins)
                          if src == i and j != i), 0) for p in paths}
        returns.append(observed.pop() if len(observed) == 1 and 0 not in observed else seconds[i])
    stocks = [Counter(seconds[i] for i in p.pending) for p in paths]
    lengths = sorted(set().union(*stocks), reverse=True)
    bounds = [(s, min(stock[s] for stock in stocks), max(stock[s] for stock in stocks))
              for s in lengths]
    return DayPlan(best.flags, tuple(returns), bounds, Counter(seconds[i] for i in best.pending))


def classify_day(records):
    plan = plan_day(records)
    return dict(enumerate(zip(plan.flags, plan.returns))) if plan else {}


def remaining_carries(records):
    plan = plan_day(records)
    return plan.remaining if plan else None
