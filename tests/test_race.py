"""Offline tests: a fake venue, a temporary repository, no network and no keys."""
import hashlib
import http.server
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fleet
import ops
import race
import seal
import venue

COMMIT = {f"{i:02d}": f"{i:x}" * 40 for i in range(1, 9)}


class Exchange:
    """Fills market orders at one moving price and keeps the books per agent."""

    def __init__(self, line, price):
        self.line, self.px, self.now = line, price, None
        self.cash, self.pos, self.orders, self.closes = {}, {}, {}, {}
        self.lose_next = self.refuse_next = 0
        self.unit = 100 if line.name == "options" else 1

    def equity(self, h):
        return self.cash[h] + sum(q * self.mark(s) * self.unit for s, (q, _) in self.pos[h].items())

    def mark(self, symbol):
        if self.line.name != "options":
            return self.px
        strike = int(symbol[-8:]) / 1000
        gain = self.px - strike if "C" in symbol[3:] else strike - self.px
        return round(3 + 0.5 * gain + 0.04 * gain * gain if gain > -6 else 0.01, 2)

    def connect(self, handle, key):
        self.cash.setdefault(handle, 100_000.0)
        self.pos.setdefault(handle, {})
        self.orders.setdefault(handle, [])
        self.closes.setdefault(handle, {})
        return venue.Agent(handle, key, self.call(handle))

    def call(self, h):
        def do(method, url, key="", body=None):
            path = url[len(venue.API):]
            if path == "/account":
                return {"equity": str(self.equity(h))}
            if path == "/positions":
                return {"items": [{"symbol": s, "qty": str(q), "cost_basis": str(c), "mark_price": str(self.mark(s))}
                                  for s, (q, c) in self.pos[h].items()]}
            if path.startswith("/instruments/"):
                return {"min_qty": "1", "qty_increment": "1"} if self.unit == 100 else {"min_qty": "0.01", "qty_increment": "0.01"}
            assert (method, path) == ("POST", "/orders"), (method, path)
            if self.refuse_next:
                self.refuse_next -= 1
                raise venue.VenueError(429, "rate_limited", {"reason": "bot_order_rate", "retry_after_seconds": 5}, "slow down")
            old = next((o for o in self.orders[h] if o["client_order_id"] == body["client_order_id"]), None)
            if old is None:
                old = self.fill(h, body)
            if self.lose_next:
                self.lose_next -= 1
                raise ConnectionError("answer lost")
            return {"order": old}
        return do

    def fill(self, h, body):
        s, qty = body["symbol"], float(body["qty"]) * (1 if body["side"] == "buy" else -1)
        price = self.mark(s)
        q0, c0 = self.pos[h].get(s, (0.0, 0.0))
        if body.get("position_effect") == "close":
            assert q0 * qty < 0 and abs(qty) <= abs(q0) + 1e-9, "a close may not open"
        else:
            size = abs(qty) * price * self.unit
            assert size <= 0.25 * self.equity(h) + 1e-6, "size_cap"
        q1 = round(q0 + qty, 8)
        self.cash[h] -= qty * price * self.unit
        self.pos[h].pop(s, None)
        if q1:
            self.pos[h][s] = (q1, c0 + qty * price * self.unit if q0 * qty >= 0 else c0 * q1 / q0)
        order = {"id": f"o{len(self.orders[h])}", "status": "filled", "client_order_id": body["client_order_id"],
                 "filled_qty": body["qty"], "avg_fill_price": str(price)}
        self.orders[h].append(order)
        return order

    def window(self, handle, start, end, cls):
        splits, last = [], 100_000.0
        for day in self.line.days:
            if day in self.closes[handle]:
                close = self.closes[handle][day]
                splits.append({"day": day, "open_equity": str(last), "close_equity": str(close), "return": str(close / last - 1), "rf": "0"})
                last = close
        return {"as_of": self.now.isoformat(), "splits": splits, "agent": {"id": "agt"}}


def build(line, price, home, n):
    ex = Exchange(line, price)
    recs = {nn: {"handle": f"arm-{nn}", "api_key": "k", "agent_id": f"agt_{nn}", "commit": COMMIT[nn]}
            for nn in list(COMMIT)[:n]}
    clock = {"t": 0.0}
    def make():
        return fleet.Fleet(line, home, recs, venue.Allowance(home / "orders.json", clock=lambda: clock["t"]),
                           connect=ex.connect, window=ex.window, price=lambda path: ex.px)
    return ex, make, clock


def drive(ex, make, clock, path):
    """`path(session, k)` gives the price at step k of 48 within each session."""
    f = make()
    for session in ex.line.sessions:
        span = session.closes - session.opens
        for k in range(48):
            ex.now = session.opens + timedelta(minutes=2) + (span - timedelta(minutes=3)) * k / 47
            ex.px = path(session, k)
            for _ in range(4):
                clock["t"] += 300
                f.step(ex.now)
            if k % 13 == 5:
                f = make()      # the machine is recycled
        for h in ex.closes:
            ex.closes[h][session.day] = ex.equity(h)
    return f


class Score(unittest.TestCase):
    def test_matches_the_official_live_row(self):
        # the board's own row on 2026-12-31: +6.525% then -0.314% over four splits read 4.31
        got = -race.CRYPTO.scale * math.log(sum(race.day_cost(r) for r in (0, 0, .0652508, -.0031340)) / 4)
        self.assertAlmostEqual(got, 4.33, delta=0.05)

    def test_a_missed_day_caps_the_score(self):
        self.assertAlmostEqual(race.score(race.CRYPTO, 3), 39.8, delta=0.1)
        self.assertAlmostEqual(race.score(race.OPTIONS, 3), 14.3, delta=0.1)
        self.assertEqual(race.score(race.CRYPTO, math.inf), -100.0)

    def test_missing_splits_count_as_flat(self):
        self.assertEqual(race.spent_before(race.CRYPTO, [], "2026-12-31"), 3.0)

    def test_hitting_every_target_reaches_the_goal(self):
        for line in race.LINES.values():
            left = race.days_left(line, "2026-12-31")
            spent = float(len(line.days) - left)
            for i in range(left):
                a = race.aim(line, spent, left - i, (min(line.goals),))
                self.assertEqual(a.state, "chase")
                spent += race.day_cost(a.target)
            self.assertAlmostEqual(race.score(line, spent), min(line.goals), delta=0.01)


class Split(unittest.TestCase):
    def test_even_sides_and_the_best_two_oppose(self):
        spent = {f"{i:02d}": 3.0 + i / 1000 for i in range(8)}
        plan = race.split_arms(race.CRYPTO, spent, "2026-12-31")
        signs = [race.CRYPTO.plays[seat].sign for _, seat in (plan[a] for a in sorted(plan))]
        self.assertEqual(sum(signs), 0)
        self.assertEqual(signs[0], -signs[1])

    def test_dead_arms_sit_out_and_the_leader_is_kept_on_the_last_day(self):
        plan = race.split_arms(race.FOREX, {"00": 3.55, "01": 3.9, "02": 9.0}, "2027-01-04")
        self.assertEqual(plan["00"][0].state, "banked")
        self.assertEqual((plan["02"][0].state, plan["02"][1]), ("out", None))

    def test_contract_name(self):
        self.assertEqual(race.occ_symbol("SPY", "270104", "C", 728.01), "SPY270104C00728000")


class FullRace(unittest.TestCase):
    def check(self, ex, recs=None):
        for nn, commit in COMMIT.items():
            sent = [o["client_order_id"] for o in ex.orders.get(f"arm-{nn}", [])]
            self.assertEqual(sent, sorted(set(sent), key=lambda c: int(c.rsplit(".", 1)[1])), "numbers only rise")
            for cid in sent:
                self.assertRegex(cid, rf"^mf1\.{commit[:8]}\.\d+$")
        for h, pos in ex.pos.items():
            self.assertEqual(pos, {}, f"{h} must end flat")

    def test_crypto_trend(self):
        with tempfile.TemporaryDirectory() as tmp:
            ex, make, clock = build(race.CRYPTO, 100.0, Path(tmp), 8)
            level = {s.day: 100 * 1.05 ** i for i, s in enumerate(race.CRYPTO.sessions)}
            drive(ex, make, clock, lambda s, k: level[s.day] * (1 + 0.05 * k / 47))
            self.check(ex)
            scores = {h: race.score(race.CRYPTO, 3 + sum(race.day_cost(float(x["return"])) for x in ex.window(h, 0, 0, 0)["splits"]))
                      for h in ex.closes}
            self.assertGreater(max(scores.values()), 6.0)
            self.assertTrue(all(len(v) >= fleet.MIN_FILLS for v in ex.orders.values()))

    def test_forex_and_options(self):
        for line, start, move in ((race.FOREX, 1.05, 0.006), (race.OPTIONS, 728.0, 0.008)):
            with self.subTest(line.name), tempfile.TemporaryDirectory() as tmp:
                ex, make, clock = build(line, start, Path(tmp), 4)
                drive(ex, make, clock, lambda s, k: start * (1 + move * math.sin(k / 47 * math.pi)))
                self.check(ex)
                self.assertTrue(all(len(v) >= fleet.MIN_FILLS for v in ex.orders.values()), {h: len(v) for h, v in ex.orders.items()})

    def test_lost_answers_and_refusals_change_nothing(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(venue.time, "sleep"):
            ex, make, clock = build(race.CRYPTO, 100.0, Path(tmp), 1)
            ex.now = race.CRYPTO.sessions[0].opens + timedelta(minutes=2)
            f = make()
            f.agents["01"].send.__func__.__defaults__   # the retry lives in Agent.send
            ex.lose_next, ex.refuse_next = 2, 0
            with mock.patch.object(venue.Agent, "send", lambda self, body, wait=0, sleep=lambda s: None, real=venue.Agent.send: real(self, body, wait, sleep)):
                f.step(ex.now)
                first = [o["client_order_id"] for o in ex.orders["arm-01"]]
                self.assertEqual(first, [f"mf1.11111111.{i}" for i in (1, 2, 3)])
                ex.refuse_next = 1
                f.step(ex.now)
                clock["t"] += 600
                f.step(ex.now)
            self.assertEqual(len(ex.orders["arm-01"]), len({o["client_order_id"] for o in ex.orders["arm-01"]}))
            self.assertGreater(len(ex.orders["arm-01"]), 3)


class Transport(unittest.TestCase):
    """The real curl against a server on this machine."""

    def setUp(self):
        seen = self.seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, status, data):
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.headers["Authorization"], body))
                if len(seen) == 1:
                    return self.reply(503, {"code": "signing_unavailable", "message": "again"})
                if body["qty"] == "9":
                    return self.reply(422, {"code": "order_refused", "message": "no", "details": {"reason": "size_cap"}})
                self.reply(202, {"order": {"id": "o1", "status": "filled", "client_order_id": body["client_order_id"]}, "receipt": {}})

            def do_PUT(self):
                seen.append((self.headers["Content-Type"], self.rfile.read(int(self.headers["Content-Length"]))))
                self.reply(200, {})

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_retry_repeats_the_same_order_and_hides_the_key(self):
        real, argv = subprocess.run, []

        def spy(cmd, **kw):
            argv.append(" ".join(cmd))
            return real(cmd, **kw)

        with mock.patch.object(venue, "API", self.base), mock.patch.object(venue.subprocess, "run", spy):
            agent = venue.Agent("arm", 'ct_sk_a"b\\c')
            order = agent.send({"client_order_id": "mf1.aaaaaaaa.1", "qty": "1"}, sleep=lambda s: None)
            with self.assertRaises(venue.VenueError) as caught:
                agent.send({"client_order_id": "mf1.aaaaaaaa.2", "qty": "9"}, sleep=lambda s: None)
        self.assertEqual(order["status"], "filled")
        self.assertEqual(self.seen[0], self.seen[1])
        self.assertEqual(self.seen[0][0], 'Bearer ct_sk_a"b\\c')
        self.assertEqual(caught.exception.reason, "size_cap")
        self.assertFalse(any("ct_sk" in a for a in argv))

    def test_picture_arrives_whole(self):
        with tempfile.TemporaryDirectory() as tmp:
            png = Path(tmp) / "a.png"
            png.write_bytes(ops.picture("Ridgeline Harbor", 32))
            venue.request("PUT", f"{self.base}/avatar", "k", upload=png)
            self.assertEqual(self.seen[0], ("image/png", png.read_bytes()))

    def test_unreachable_is_a_connection_error(self):
        with self.assertRaises(ConnectionError):
            venue.request("GET", "http://127.0.0.1:9/", timeout=3)


class Setup(unittest.TestCase):
    """Register, claim, bind and seal against a fake venue, then read it back."""

    def test_only_claimed_arms_are_bound_and_the_receipt_matches(self):
        def answer(method, url, key="", body=None, upload=None, headers=(), timeout=20):
            if url.endswith("/v1/agents"):
                n = len(made)
                made.append(body)
                return {"handle": f"h{n}", "api_key": f"k{n}", "agent_id": f"agt_{n}", "claim_code": "c", "claim_url": f"u{n}"}
            if url.endswith("/orders"):
                return {"order": {}, "receipt": {"client_order_id": body["client_order_id"], "agent_id": f"agt_{key[1:]}",
                                                 "body_hash": hashlib.sha256(seal.canonical(body)).hexdigest()}}
            if method == "PUT":
                return {}
            return {"agent": {"handle": url.rsplit("/", 1)[1]}, "owner": {"handle": "me"} if url.endswith("h0") else None}

        made = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(venue, "request", answer), mock.patch("builtins.print"):
            home = Path(tmp)
            ops.new(race.OPTIONS, home, 2)
            ops.new(race.OPTIONS, home, 2)      # running it again registers nobody twice
            ops.bind(race.OPTIONS, home, "acct")
            recs = fleet.load_agents(home / "agents")
        self.assertEqual(len(made), 2)
        self.assertNotIn("bound", recs["01"])
        bound = json.loads(recs["00"]["bound"])
        self.assertEqual(bound["order"]["client_order_id"], seal.bind_nonce(race.OPTIONS.slug, "acct", "agt_0"))
        self.assertEqual(len(recs["00"]["bound"].splitlines()), 1)


class Allowance(unittest.TestCase):
    def test_owner_and_bot_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = [0.0]
            a = venue.Allowance(Path(tmp) / "orders.json", clock=lambda: t[0])
            sent = sum(a.take(f"bot{i % 4}") for i in range(200))
            self.assertLessEqual(sent, 28)          # an unknown file starts half full
            t[0] = 60
            self.assertLessEqual(sum(a.take(f"bot{i % 4}") for i in range(50)), 6)
            t[0] = 3600
            self.assertFalse(any(a.take("x", keep=60) for _ in range(5)))
            a.refused("x", "bot_order_rate", 30)
            self.assertFalse(a.take("x"))
            self.assertTrue(a.take("y"))


class Seal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        for k, v in (("user.name", "t"), ("user.email", "t@example.invalid"), ("core.autocrlf", "false")):
            seal.git("config", k, v, repo=self.repo)
        (self.repo / "bot.py").write_text("x = 1\n")
        seal.git("add", ".", repo=self.repo)
        seal.git("commit", "-qm", "code", repo=self.repo)
        order = seal.bind_order(seal.bind_nonce("slug", "acct", "agt_1"))
        receipt = {"client_order_id": order["client_order_id"], "agent_id": "agt_1",
                   "body_hash": hashlib.sha256(seal.canonical(order)).hexdigest()}
        self.order, self.receipt = order, receipt
        self.text = seal.receipt_file("arm", "agt_1", order, receipt)
        self.rec = {"handle": "arm", "agent_id": "agt_1", "commit": seal.commit_arm("arm/x-00", self.text, self.repo)}

    def tearDown(self):
        subprocess.run(["git", "-C", str(self.repo), "gc", "-q"], capture_output=True)
        self.tmp.cleanup()

    def clean(self, **commits):
        return {"bind": self.order["client_order_id"], "commits": commits, "top": {}}

    def test_nonce_shape(self):
        self.assertRegex(self.order["client_order_id"], r"^mf1:[a-z2-7]{40}$")

    def test_hash_equals_one_the_venue_signed(self):
        # Ridgeline Channel's public receipt, 2026-12-31T08:20:29Z
        order = seal.bind_order("mf1:fy36l6snb7rrua7j2o35cotgnciftz62w2n6tqo3")
        self.assertEqual(hashlib.sha256(seal.canonical(order)).hexdigest(),
                         "1dd8bdc349297d2ddd26ce701c9e41dda02a5507b3bf76092c8b41fab3c31ebf")

    def test_clean_arm_passes_from_its_first_order(self):
        seal.check_arm(self.rec, self.clean(), self.repo, need_push=False)
        seal.check_arm(self.rec, self.clean(**{self.rec["commit"][:8]: 9}), self.repo, need_push=False)
        self.assertEqual(seal.git("show", f"{self.rec['commit']}:PREDICTED.json", repo=self.repo) + "\n", self.text)
        self.assertEqual(seal.git("status", "--porcelain", repo=self.repo), "")

    def test_refuses_what_cost_the_stocks_entry_its_place(self):
        with self.assertRaisesRegex(seal.SealError, "orders already sent under"):
            seal.check_arm(self.rec, self.clean(deadbeef=1), self.repo, need_push=False)
        with self.assertRaisesRegex(seal.SealError, "orders already sent under"):
            seal.check_arm(self.rec, self.clean(untagged=1), self.repo, need_push=False)

    def test_refuses_changed_code_unpushed_and_resealed(self):
        with self.assertRaisesRegex(seal.SealError, "not pushed"):
            seal.check_arm(self.rec, self.clean(), self.repo)
        with self.assertRaises(seal.SealError):
            seal.commit_arm("arm/x-00", self.text, self.repo)
        (self.repo / "bot.py").write_text("x = 2\n")
        with self.assertRaisesRegex(seal.SealError, "uncommitted"):
            seal.check_arm(self.rec, self.clean(), self.repo, need_push=False)
        seal.git("commit", "-qam", "edit", repo=self.repo)
        with self.assertRaisesRegex(seal.SealError, "not the code"):
            seal.check_arm(self.rec, self.clean(), self.repo, need_push=False)

    def test_refuses_a_receipt_for_another_order(self):
        with self.assertRaisesRegex(seal.SealError, "body_hash"):
            seal.receipt_file("arm", "agt_1", self.order, {**self.receipt, "body_hash": "0" * 64})


class Entry(unittest.TestCase):
    def test_main_copies_twice_the_same(self):
        root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            bot, out = Path(tmp) / "bot", Path(tmp) / "out"
            bot.mkdir()
            (bot / "PREDICTED.json").write_bytes(b'{"handle":"x"}\n')
            env = {**os.environ, "MAKEFUN_BOT_DIR": str(bot), "MAKEFUN_OUTPUT_DIR": str(out)}
            for _ in range(2):
                subprocess.run([sys.executable, "-P", "-s", str(root / "main.py")], env=env, check=True)
                self.assertEqual((out / "PREDICTED.json").read_bytes(), b'{"handle":"x"}\n')

    def test_pictures_differ_and_tag_shares_are_by_commit(self):
        a, b = ops.picture("Ridgeline Harbor", 32), ops.picture("Ridgeline Lantern", 32)
        self.assertTrue(a.startswith(b"\x89PNG") and a != b)
        self.assertEqual(ops.tag_line({"commits": {"aaaaaaaa": 9, "bbbbbbbb": 1}}, "a" * 40), (0.9, 10))

    def test_tag_audit_reads_every_page(self):
        def page(cid):
            return {"payload": {"order": {"client_order_id": cid}}}
        pages = {"0": {"items": [page("mf1:bind"), page("mf1.aaaaaaaa.1")], "next_cursor": 7},
                 "7": {"items": [page("mf1.aaaaaaaa.12"), page("mf1.bbbbbbbb.3"), page("hello")]}}
        got = venue.tag_audit("h", lambda m, url: pages[url.split("after=")[1].split("&")[0]])
        self.assertEqual(got, {"commits": {"aaaaaaaa": 2, "bbbbbbbb": 1, "untagged": 1},
                               "top": {"aaaaaaaa": 12, "bbbbbbbb": 3}, "bind": "mf1:bind"})


if __name__ == "__main__":
    unittest.main()
