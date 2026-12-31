"""Pure race logic: score arithmetic, sessions, the daily split, one arm's next move.

No network, no clock, no files. Everything takes `now` and returns a value.

The idea. A paid place is decided by MPPM(gamma=10), which is a mean of
g = (1 + r) ** -9 over the race's days. A flat day costs 1.0, a -3% day costs
1.32, and no gain can ever pay back more than the 1.0 a day started with. So a
tight stop does not protect a score: it turns most days into small losses that
cannot be recovered. An arm here either reaches the return its goal needs, or it
is out. Several openly declared sibling arms start each day split evenly between
long and short, so while arms remain some of them are on the right side. This is
coverage of paths, not a forecast.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

GAMMA_POWER = -9.0


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Session:
    day: str            # the split's own label on the signed window
    opens: datetime     # first instant an arm may trade for this split
    closes: datetime    # every arm is flat by here when the line says so
    expiry: str = ""    # options only: yymmdd of the contract to hold


@dataclass(frozen=True)
class Play:
    symbols: tuple      # venues of one exposure, tried in turn
    sign: int           # +1 long, -1 short; options are always bought
    right: str = ""     # "C" or "P" for options
    price_path: str = ""  # public price history used only to size orders


@dataclass(frozen=True)
class Line:
    name: str
    slug: str
    window: tuple
    window_class: str
    asset_class: str
    periods: int
    days: tuple         # every split of the race, in order
    sessions: tuple     # the splits still tradable when this was written
    plays: tuple        # long and short alternate, so any prefix is balanced
    gross: float        # exposure (premium for options) over the day's opening equity
    chunk: float        # one order over equity; the venue refuses above 0.25
    goals: tuple        # final scores to aim for, highest first
    max_day: float      # a larger one-day target counts as out of reach
    stop: float         # day loss at which an arm gives up
    exit_cost: float    # return an exit is expected to cost
    carry: bool         # may hold through the end of a session
    entry_cutoff: timedelta  # no new exposure this close to a session's end

    @property
    def scale(self) -> float:
        return self.periods / 9.0


PERP = "-PERP.HYPERLIQUID"


def _perp(base: str, sign: int) -> Play:
    return Play((base + PERP,), sign, price_path=f"crypto/{base.lower()}")


def _pair(sign: int) -> Play:
    return Play(("EUR-USD.MASSIVE_FX", "EUR-USD.KRAKEN"), sign, price_path="fx/eur-usd")


def _option(right: str) -> Play:
    return Play(("SPY",), 1, right, "stock/spy")


CRYPTO = Line(
    name="crypto", slug="predicted-crypto-week-02",
    window=("2026-12-28T21:54:00Z", "2027-01-04T21:54:00Z"),
    window_class="crypto", asset_class="crypto", periods=365,
    days=("2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31",
          "2027-01-01", "2027-01-02", "2027-01-03", "2027-01-04"),
    sessions=(
        Session("2026-12-31", utc("2026-12-31T00:00"), utc("2027-01-01T00:00")),
        Session("2027-01-01", utc("2027-01-01T00:00"), utc("2027-01-02T00:00")),
        Session("2027-01-02", utc("2027-01-02T00:00"), utc("2027-01-03T00:00")),
        Session("2027-01-03", utc("2027-01-03T00:00"), utc("2027-01-04T00:00")),
        Session("2027-01-04", utc("2027-01-04T00:00"), utc("2027-01-04T21:35")),
    ),
    plays=(_perp("ZEC", 1), _perp("ZEC", -1), _perp("HYPE", 1), _perp("HYPE", -1)),
    gross=4.4, chunk=0.235, goals=(14.0, 10.0, 6.5), max_day=0.35, stop=0.25,
    exit_cost=0.003, carry=True, entry_cutoff=timedelta(hours=2))

FOREX = Line(
    name="forex", slug="predicted-forex-week-01",
    window=("2026-12-27T18:38:00Z", "2027-01-04T22:00:00Z"),
    window_class="fx", asset_class="fx", periods=260,
    days=("2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04"),
    sessions=(
        Session("2026-12-31", utc("2026-12-30T22:20"), utc("2026-12-31T21:40")),
        Session("2027-01-04", utc("2027-01-03T22:20"), utc("2027-01-04T21:40")),
    ),
    plays=(_pair(1), _pair(-1)),
    gross=12.0, chunk=0.235, goals=(5.0, 3.0, 1.8), max_day=0.15, stop=0.25,
    exit_cost=0.0015, carry=False, entry_cutoff=timedelta(minutes=75))

OPTIONS = Line(
    name="options", slug="predicted-options-all-week-01",
    window=("2026-12-27T18:38:00Z", "2027-01-04T21:30:00Z"),
    window_class="option", asset_class="option", periods=252,
    days=("2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04"),
    sessions=(
        Session("2026-12-31", utc("2026-12-31T14:35"), utc("2026-12-31T20:45"), "270104"),
        Session("2027-01-04", utc("2027-01-04T14:35"), utc("2027-01-04T20:45"), "270105"),
    ),
    plays=(_option("C"), _option("P")),
    gross=0.75, chunk=0.15, goals=(12.0, 8.0, 5.5), max_day=0.60, stop=0.65,
    exit_cost=0.01, carry=False, entry_cutoff=timedelta(minutes=60))

LINES = {line.name: line for line in (CRYPTO, FOREX, OPTIONS)}


# --- score arithmetic -------------------------------------------------------

def day_cost(ret: float, risk_free: float = 0.0) -> float:
    """g for one split; infinite once the account is gone."""
    gross = (1.0 + ret) / (1.0 + risk_free)
    return math.inf if gross <= 0 else gross ** GAMMA_POWER


def score(line: Line, total_cost: float) -> float:
    """Final MPPM of a whole race whose day costs add up to `total_cost`."""
    if not math.isfinite(total_cost):
        return -100.0
    return max(-100.0, -line.scale * math.log(total_cost / len(line.days)))


def spent_before(line: Line, splits: list, day: str) -> float:
    """Costs already fixed before `day`. A split the window lacks was flat."""
    seen = {s["day"]: day_cost(float(s["return"]), float(s.get("rf") or 0)) for s in splits}
    return sum(seen.get(d, 1.0) for d in line.days if d < day)


def days_left(line: Line, day: str) -> int:
    return sum(1 for d in line.days if d >= day)


@dataclass(frozen=True)
class Aim:
    state: str          # "chase", "banked" or "out"
    goal: float = 0.0
    target: float = 0.0  # return to reach today


def aim(line: Line, spent: float, left: int, goals: tuple | None = None) -> Aim:
    """The highest goal still in reach, and today's equal share of it."""
    for goal in goals or line.goals:
        budget = len(line.days) * math.exp(-goal / line.scale)
        if spent + left <= budget:
            return Aim("banked", goal)
        share = (budget - spent) / left if left else 0.0
        if share <= 0:
            continue
        target = share ** (1.0 / GAMMA_POWER) - 1.0
        if target <= line.max_day:
            return Aim("chase", goal, max(target, 0.01))
    return Aim("out")


# --- the daily split --------------------------------------------------------

def split_arms(line: Line, spent: dict, day: str, goals: tuple | None = None) -> dict:
    """arm -> (Aim, play index or None) for one session.

    Arms still chasing are ordered by score and dealt the plays in turn, so the
    best two always sit on opposite sides of the same market. On the last
    session the leader keeps what it has once any goal is already banked flat.
    """
    left = days_left(line, day)
    goals = goals or line.goals
    order = sorted(spent, key=lambda a: (spent[a], a))
    plan, seat = {}, 0
    for place, arm in enumerate(order):
        a = aim(line, spent[arm], left, goals)
        flat = score(line, spent[arm] + left)
        if place == 0 and left == 1 and a.state == "chase" and flat >= min(goals):
            a = Aim("banked", min(goals))
        if a.state == "chase":
            plan[arm] = (a, seat % len(line.plays))
            seat += 1
        else:
            plan[arm] = (a, None)
    return plan


def session_at(line: Line, now: datetime) -> Session | None:
    for s in line.sessions:
        if s.opens <= now < s.closes:
            return s
    return None


# --- one arm's next move ----------------------------------------------------

@dataclass(frozen=True)
class Holding:
    symbol: str
    qty: float
    cost: float         # absolute dollars paid for it


@dataclass(frozen=True)
class Move:
    kind: str           # "hold", "close" or "add"
    why: str = ""
    symbol: str = ""
    dollars: float = 0.0
    latch: str = ""     # set once the day is over for this arm


def next_move(line: Line, session: Session, now: datetime, *, target: float, sign: int,
              symbols: tuple, equity: float, opening: float, holdings: list,
              latch: str = "") -> Move:
    """Close first, then stop or take profit, then build toward full size."""
    ret = equity / opening - 1.0
    if not latch and ret >= target + line.exit_cost:
        latch = "target"
    if not latch and ret <= -line.stop:
        latch = "stop"
    if latch or not symbols:
        return Move("close" if holdings else "hold", latch or "no play today", latch=latch)
    if not line.carry or session is line.sessions[-1]:
        if now >= session.closes - timedelta(minutes=5):
            return Move("close" if holdings else "hold", "session end")
    if any(h.symbol not in symbols or h.qty * sign < 0 for h in holdings):
        return Move("close", "yesterday's side")
    if now >= session.closes - line.entry_cutoff and (not line.carry or session is line.sessions[-1]):
        return Move("hold", "too late to add")
    held = sum(h.cost for h in holdings)
    gap = line.gross * opening - held
    size = min(gap, line.chunk * equity)
    if size < 0.4 * line.chunk * equity:
        return Move("hold", "full size")
    lightest = min(symbols, key=lambda s: sum(h.cost for h in holdings if h.symbol == s))
    return Move("add", "build", lightest, size)


def occ_symbol(root: str, expiry: str, right: str, spot: float) -> str:
    """The at-the-money contract, whole-dollar strike, in OCC form."""
    return f"{root}{expiry}{right}{round(spot) * 1000:08d}"
