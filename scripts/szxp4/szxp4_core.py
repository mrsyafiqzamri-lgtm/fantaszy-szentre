"""Experimental fixture-level fantasy points distribution (not production).
Rates and conditional minute probabilities must be supplied from deadline-safe
inputs. This is a scoring kernel, not a trained player/team model.
"""
from dataclasses import dataclass
from math import exp, isfinite
from typing import Mapping

GOAL_POINTS = {1: 10, 2: 6, 3: 5, 4: 4}
CS_POINTS = {1: 4, 2: 4, 3: 1, 4: 0}
DC_THRESHOLD = {2: 10, 3: 12, 4: 12}
PMF = dict[int, float]


def probability(value: float) -> float:
    if not isfinite(value) or not 0 <= value <= 1:
        raise ValueError("invalid probability")
    return value


def rate(value: float) -> float:
    if not isfinite(value) or not 0 <= value <= 100:
        raise ValueError("invalid per-90 rate")
    return value


def add(out: PMF, points: int, mass: float):
    if mass:
        out[points] = out.get(points, 0.0) + mass


def convolve(a: Mapping[int, float], b: Mapping[int, float]) -> PMF:
    out: PMF = {}
    for x, px in a.items():
        for y, py in b.items():
            add(out, x + y, px * py)
    return out


def poisson(lam: float) -> dict[int, float]:
    """Tail-truncated at <= 1e-12 probability, normalized."""
    rate(lam)
    p = exp(-lam)
    out = {0: p}
    mass = p
    for k in range(1, 500):
        if mass >= 1 - 1e-12:
            break
        p *= lam / k
        out[k] = p
        mass += p
    if mass < 1 - 1e-10:
        raise ArithmeticError("Poisson tail did not converge")
    return {k: p / mass for k, p in out.items()}


def transform(dist: Mapping[int, float], scoring) -> PMF:
    out: PMF = {}
    for k, mass in dist.items():
        add(out, scoring(k), mass)
    return out


@dataclass(frozen=True)
class Minutes:
    minutes: int
    probability: float


@dataclass(frozen=True)
class Fixture:
    position: int
    minutes: tuple[Minutes, ...]
    goals90: float             # Expected goals scored by this player
    assists90: float           # FPL assist rate, not unadjusted provider xA
    conceded90: float          # Expected opposition team goals
    saves90: float
    defensive90: float         # CBIT for DEF, CBIRT for MID/FWD
    yellow_probability90: float
    red_probability90: float
    own_goal90: float
    penalty_miss90: float
    penalty_save90: float
    bonus_while_playing: tuple[float, float, float, float]  # Conditional 0..3


def validate(f: Fixture):
    if f.position not in GOAL_POINTS:
        raise ValueError("invalid FPL position")
    if not f.minutes or abs(sum(m.probability for m in f.minutes) - 1) > 1e-9:
        raise ValueError("minutes probabilities must sum to one")
    for m in f.minutes:
        if type(m.minutes) is not int or not 0 <= m.minutes <= 90:
            raise ValueError("minutes outside 0..90")
        probability(m.probability)
    for v in (f.goals90, f.assists90, f.conceded90, f.saves90,
              f.defensive90, f.own_goal90, f.penalty_miss90, f.penalty_save90):
        rate(v)
    probability(f.yellow_probability90)
    probability(f.red_probability90)
    if f.yellow_probability90 + f.red_probability90 > 1:
        raise ValueError("card event probabilities exceed one")
    if len(f.bonus_while_playing) != 4 or abs(sum(f.bonus_while_playing) - 1) > 1e-9:
        raise ValueError("bonus probabilities must sum to one")
    for v in f.bonus_while_playing:
        probability(v)
    if f.position != 1 and (f.saves90 or f.penalty_save90):
        raise ValueError("only GKs can earn save points")


def fixture_distribution(f: Fixture) -> PMF:
    """Unconditional PMF of a player in one fixture.

    Conditional on a minutes scenario the different scoring streams are
    independent approximations, except conceded goals and clean sheets use
    the same distribution. Red-card goals conceded after dismissal and BPS
    dependencies require a later event-level match simulator.
    """
    validate(f)
    result: PMF = {}
    pos = f.position
    for scenario in f.minutes:
        m, weight = scenario.minutes, scenario.probability
        if weight == 0:
            continue
        if m == 0:
            add(result, 0, weight)
            continue
        share = m / 90
        dist: PMF = {1 + int(m >= 60): 1.0}
        parts = [
            transform(poisson(f.goals90 * share), lambda x: x * GOAL_POINTS[pos]),
            transform(poisson(f.assists90 * share), lambda x: x * 3),
            transform(poisson(f.conceded90 * share), lambda x:
                (CS_POINTS[pos] if m >= 60 and x == 0 else 0)
                - (x // 2 if pos in (1, 2) else 0)),
            transform(poisson(f.own_goal90 * share), lambda x: -2*x),
            transform(poisson(f.penalty_miss90 * share), lambda x: -2*x),
        ]
        if pos == 1:
            parts.extend([
                transform(poisson(f.saves90 * share), lambda x: x//3),
                transform(poisson(f.penalty_save90 * share), lambda x: 5*x),
            ])
        else:
            parts.append(transform(poisson(f.defensive90 * share),
                lambda x: 2 if x >= DC_THRESHOLD[pos] else 0))
        # Mutually exclusive card outcomes, scaled by exposure. The red case
        # includes the red-card penalty (not an extra yellow-card penalty).
        y, r = f.yellow_probability90 * share, f.red_probability90 * share
        parts.extend([{0: 1-y-r, -1: y, -3: r}, dict(enumerate(f.bonus_while_playing))])
        for part in parts:
            dist = convolve(dist, part)
        for points, p in dist.items():
            add(result, points, p * weight)
    return result


def gameweek_distribution(fixtures: tuple[Fixture, ...]) -> PMF:
    """Independent-fixture approximation; exact blank GW has zero points."""
    total: PMF = {0: 1.0}
    for fixture in fixtures:
        total = convolve(total, fixture_distribution(fixture))
    return total


def summarize(dist: Mapping[int, float]) -> dict:
    if not dist or abs(sum(dist.values()) - 1) > 1e-8:
        raise ValueError("invalid probability distribution")
    def quantile(q):
        running = 0
        for points, mass in sorted(dist.items()):
            running += mass
            if running >= q:
                return points
        return max(dist)
    mean = sum(points * mass for points, mass in dist.items())
    return {"xp": mean, "floor_p10": quantile(.1), "median": quantile(.5),
            "ceiling_p90": quantile(.9),
            "p_haul_10": sum(p for x,p in dist.items() if x >= 10),
            "p_blank_le_2": sum(p for x,p in dist.items() if x <= 2),
            "p_negative": sum(p for x,p in dist.items() if x < 0)}
