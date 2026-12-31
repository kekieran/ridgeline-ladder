"""Run every sibling arm of one line in one process.

    python fleet.py crypto --home ~/ridgeline-home
    python fleet.py forex  --home ~/ridgeline-home
    python fleet.py options --home ~/ridgeline-home

Safe to start again at any time: a second copy exits, the day's plan and each
arm's order counter are on disk before an order leaves, and positions are always
read from the venue. Paper trading only.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import logging.handlers
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

import race
import seal
import venue

LOG = logging.getLogger("ridgeline")
KEEP = {"options": 2.0, "forex": 5.0, "crypto": 12.0}   # orders left for the other lines
ADDS_PER_PASS = 3
SETTLE = timedelta(seconds=90)      # let the venue store the last split first
MIN_FILLS = 10


def load_agents(folder: Path) -> dict:
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("[0-9][0-9].json"))}


@contextlib.contextmanager
def only_copy(path: Path):
    """Hold `path` for the life of the process; yields False if another does."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as fh:
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


class Fleet:
    def __init__(self, line: race.Line, home: Path, agents: dict, allowance, *,
                 connect=venue.Agent, window=venue.window, price=venue.latest_price):
        self.line, self.home, self.records = line, Path(home), agents
        self.allowance, self.window, self.price = allowance, window, price
        self.agents = {nn: connect(r["handle"], r["api_key"]) for nn, r in agents.items()}
        self.steps: dict = {}       # symbol -> (min_qty, qty_increment)
        self.path = self.home / "state.json"
        self.state = {"plan": {}, "count": {}, "pause": {}}
        if self.path.exists():
            self.state.update(json.loads(self.path.read_text(encoding="utf-8")))

    def save(self) -> None:
        venue.write_json(self.path, self.state)

    # -- the day's plan

    def goals(self) -> tuple | None:
        """`goals.json` in the home folder, such as [18, 12], moves the aim as
        the live cut-offs move. It is data: the committed code does not change."""
        with contextlib.suppress(FileNotFoundError):
            return tuple(sorted((float(g) for g in json.loads((self.home / "goals.json").read_text())), reverse=True))
        return None

    def make_plan(self, session: race.Session) -> dict:
        spent, opening, flat = {}, {}, {}
        for nn, rec in self.records.items():
            win = self.window(rec["handle"], *self.line.window, self.line.window_class)
            if race.utc(win["as_of"][:19]) < session.opens:
                raise ConnectionError(f"{rec['handle']}: window not past the open yet")
            today = [s for s in win["splits"] if s["day"] == session.day]
            spent[nn] = race.spent_before(self.line, win["splits"], session.day)
            opening[nn] = float(today[0]["open_equity"]) if today else self.agents[nn].equity()
            flat[nn] = race.score(self.line, spent[nn] + race.days_left(self.line, session.day))
        deal = race.split_arms(self.line, spent, session.day, self.goals())
        contracts = {}
        if self.line.name == "options":
            spot = self.price(self.line.plays[0].price_path)
            contracts = {p.right: race.occ_symbol(p.symbols[0], session.expiry, p.right, spot) for p in self.line.plays}
        arms = {}
        for nn, (aim, seat) in deal.items():
            play = self.line.plays[seat] if seat is not None else None
            symbols = [] if play is None else [contracts[play.right]] if play.right else list(play.symbols)
            arms[nn] = {"state": aim.state, "goal": aim.goal, "target": round(aim.target, 5), "symbols": symbols,
                        "sign": play.sign if play else 0, "price_path": play.price_path if play else "",
                        "opening": opening[nn], "score_if_flat": round(flat[nn], 2), "latch": ""}
            LOG.info("%s %s %s goal %.1f target %+.2f%% %s%s (flat %.2f)", session.day, self.records[nn]["handle"],
                     aim.state, aim.goal, 100 * aim.target, "short " if arms[nn]["sign"] < 0 else "long " if symbols else "",
                     "/".join(symbols), flat[nn])
        return {"day": session.day, "arms": arms}

    # -- orders

    def step_of(self, agent, symbol: str) -> tuple:
        if symbol not in self.steps:
            info = agent.instrument(symbol)
            self.steps[symbol] = Decimal(str(info["min_qty"])), Decimal(str(info["qty_increment"]))
        return self.steps[symbol]

    def order(self, nn: str, symbol: str, side: str, qty: str, close: bool) -> dict | None:
        """One tagged market order, or None when it could not go now."""
        rec, agent = self.records[nn], self.agents[nn]
        if not self.allowance.take(rec["handle"], 0.0 if close else KEEP[self.line.name]):
            return None
        self.state["count"][nn] = self.state["count"].get(nn, 0) + 1
        self.save()     # the number is used up even if the answer is lost
        body = {"client_order_id": f"mf1.{rec['commit'][:8]}.{self.state['count'][nn]}", "symbol": symbol,
                "asset_class": self.line.asset_class, "side": side, "type": "market", "qty": qty,
                "time_in_force": "day" if self.line.name == "options" else "gtc"}
        if close:
            body["position_effect"] = "close"
        try:
            done = agent.send(body)
        except venue.VenueError as exc:
            if exc.status == 429:
                self.allowance.refused(rec["handle"], exc.reason, float(exc.details.get("retry_after_seconds") or 20))
            elif not close:     # no room, no margin, closed market: ask again later, not every pass
                minutes = 1 if exc.reason == "volume_cap" else 15
                self.state["pause"][nn] = time.time() + 60 * minutes
            LOG.warning("%s %s %s %s refused: %s", rec["handle"], side, qty, symbol, exc)
            return None
        LOG.info("%s %s %s %s %s filled %s at %s", rec["handle"], body["client_order_id"], side, qty, symbol,
                 done.get("filled_qty"), done.get("avg_fill_price"))
        return done

    def close_all(self, nn: str, positions: list) -> None:
        for p in positions:
            qty = str(p["qty"])
            side, qty = ("buy", qty[1:]) if qty.startswith("-") else ("sell", qty)
            parts = [qty]
            if self.line.name == "options":     # whole contracts; enough separate orders to reach ten fills
                n = min(4, max(1, MIN_FILLS - self.state["count"].get(nn, 0)), int(float(qty)))
                each = int(float(qty)) // n
                parts = [str(each)] * (n - 1) + [str(int(float(qty)) - each * (n - 1))]
            for part in parts:
                if self.order(nn, p["symbol"], side, part, close=True) is None:
                    return

    def size(self, nn: str, arm: dict, symbol: str, dollars: float, positions: list) -> str | None:
        held = next((p for p in positions if p["symbol"] == symbol and p.get("mark_price")), None)
        lowest, step = self.step_of(self.agents[nn], symbol)
        if self.line.name == "options":
            if held is None:
                return "1"      # one contract first: its fill is the only honest quote
            each = 100 * float(held["mark_price"])
        else:
            each = float(held["mark_price"]) if held else self.price(arm["price_path"])
        qty = (Decimal(str(dollars / each)) / step).to_integral_value(ROUND_DOWN) * step
        return format(qty.normalize(), "f") if qty >= lowest else None

    # -- one pass

    def run_arm(self, nn: str, session: race.Session, now: datetime) -> None:
        arm, agent = self.state["plan"]["arms"][nn], self.agents[nn]
        for _ in range(ADDS_PER_PASS):
            positions, equity = agent.positions(), agent.equity()
            holdings = [race.Holding(p["symbol"], float(p["qty"]), abs(float(p.get("cost_basis") or 0))) for p in positions]
            move = race.next_move(self.line, session, now, target=arm["target"], sign=arm["sign"],
                                  symbols=tuple(arm["symbols"]), equity=equity, opening=arm["opening"],
                                  holdings=holdings, latch=arm["latch"])
            if move.latch and move.latch != arm["latch"]:
                arm["latch"] = move.latch
                self.save()
                LOG.info("%s done for the day: %s at %+.2f%%", agent.handle, move.latch, 100 * (equity / arm["opening"] - 1))
            if move.kind == "close":
                return self.close_all(nn, positions)
            if move.kind == "hold" or time.time() < self.state["pause"].get(nn, 0):
                return
            qty = self.size(nn, arm, move.symbol, move.dollars, positions)
            if qty is None or self.order(nn, move.symbol, "buy" if arm["sign"] > 0 else "sell", qty, close=False) is None:
                return

    def step(self, now: datetime) -> None:
        session = race.session_at(self.line, now)
        if session is None:
            return
        if self.state["plan"].get("day") != session.day:
            if now < session.opens + SETTLE:
                return
            self.state["plan"] = self.make_plan(session)
            self.save()
        for nn in self.records:
            if nn not in self.state["plan"]["arms"]:
                continue        # joined after today's split; it is dealt in tomorrow
            try:
                self.run_arm(nn, session, now)
            except (ConnectionError, venue.VenueError, KeyError, ValueError) as exc:
                LOG.warning("%s: %s", self.records[nn]["handle"], exc)


def sealed_agents(home: Path, need_push: bool = True) -> tuple:
    """Only arms whose code, commit and past orders agree, with their counters."""
    good, count = {}, {}
    for nn, rec in load_agents(home / "agents").items():
        try:
            orders = venue.tag_audit(rec["handle"])
            seal.check_arm(rec, orders, need_push=need_push)
        except (seal.SealError, ConnectionError, venue.VenueError) as exc:
            LOG.error("NOT TRADING %s", exc)
            continue
        good[nn], count[nn] = rec, orders["top"].get(rec["commit"][:8], 0)
    return good, count


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("line", choices=race.LINES)
    ap.add_argument("--home", type=Path, required=True, help="private folder, outside this repository")
    ap.add_argument("--allowance", type=Path, help="shared order allowance file (default: <home>/orders.json)")
    ap.add_argument("--poll", type=float, default=10.0)
    args = ap.parse_args()
    line, home = race.LINES[args.line], args.home.expanduser() / args.line
    home.mkdir(parents=True, exist_ok=True)
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(levelname)s %(message)s", handlers=[
        logging.StreamHandler(),
        logging.handlers.RotatingFileHandler(home / "fleet.log", maxBytes=4_000_000, backupCount=3, encoding="utf-8")])
    with only_copy(home / "fleet.lock") as mine:
        if not mine:
            print(f"{args.line}: already running")
            return 3
        agents, count = sealed_agents(home)
        if not agents:
            LOG.error("no arm may trade; fix the lines above")
            return 4
        fleet = Fleet(line, home, agents, venue.Allowance(args.allowance or args.home.expanduser() / "orders.json"))
        for nn, top in count.items():
            fleet.state["count"][nn] = max(top, fleet.state["count"].get(nn, 0))
        LOG.info("%s: %d arms sealed and running", line.name, len(agents))
        while datetime.now(timezone.utc) < line.sessions[-1].closes:
            started = time.monotonic()
            try:
                fleet.step(datetime.now(timezone.utc))
            except (ConnectionError, venue.VenueError, KeyError, ValueError) as exc:
                LOG.warning("pass skipped: %s", exc)
            time.sleep(max(1.0, args.poll - (time.monotonic() - started)))
        LOG.info("race over")
    return 0


if __name__ == "__main__":
    sys.exit(main())
