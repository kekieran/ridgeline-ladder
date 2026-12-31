"""predicted.gg over curl, the owner-wide order allowance, and the public tag audit.

curl because the race machine's network drops urllib responses. The key travels
on curl's stdin, never on its command line, so it shows in no process list.
"""
from __future__ import annotations

import collections
import contextlib
import json
import math
import os
import re
import subprocess
import time
from pathlib import Path

API = "https://api.predicted.gg/v1"
TAG = re.compile(r"^mf1\.([0-9a-f]{8})\.(\d+)$")
FINAL = {"filled", "cancelled", "rejected", "expired"}


class VenueError(RuntimeError):
    def __init__(self, status: int, code: str, details: dict, text: str):
        super().__init__(f"HTTP {status} {code}: {text[:240]}")
        self.status, self.code, self.details = status, code, details

    @property
    def reason(self) -> str:
        return str(self.details.get("reason") or self.code)


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def request(method: str, url: str, key: str = "", body: dict | None = None,
            upload: Path | None = None, headers: tuple = (), timeout: int = 20):
    """One JSON call. Raises VenueError on a refusal, ConnectionError on silence."""
    conf = [f"url = {_quote(url)}", f"request = {_quote(method)}", 'header = "Accept: application/json"']
    conf += [f"header = {_quote(h)}" for h in headers]
    if key:
        conf.append(f"header = {_quote('Authorization: Bearer ' + key)}")
    if body is not None:
        conf.append('header = "Content-Type: application/json"')
        conf.append(f"data-raw = {_quote(json.dumps(body, separators=(',', ':')))}")
    if upload is not None:
        conf.append('header = "Content-Type: image/png"')
        conf.append(f"data-binary = {_quote('@' + upload.as_posix())}")
    try:
        done = subprocess.run(["curl", "-sS", "--max-time", str(timeout), "-w", "\n%{http_code}", "-K", "-"],
                              input="\n".join(conf).encode(), capture_output=True, timeout=timeout + 5)
    except subprocess.TimeoutExpired as exc:
        raise ConnectionError(f"{method} {url}: timed out") from exc
    text, _, status = done.stdout.decode("utf-8", "replace").rpartition("\n")
    if not status.isdigit() or int(status) == 0:
        raise ConnectionError(f"{method} {url}: {done.stderr.decode('utf-8', 'replace')[:200]}")
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        data = {"code": "not_json", "message": text[:200]}
    if int(status) >= 400:
        raise VenueError(int(status), str(data.get("code", "")), data.get("details") or {}, str(data.get("message", text)))
    return data


@contextlib.contextmanager
def locked(path: Path):
    """An exclusive lock beside `path`, on Linux and on Windows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{path}.lock", "a+b") as fh:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield


def write_json(path: Path, data, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f"{path.name}.{os.getpid()}.part")
    part.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    if private:
        os.chmod(part, 0o600)
    os.replace(part, path)


class Allowance:
    """The venue takes 60 orders at once then 6 a minute from one person, and 30
    then 3 a minute from one bot. Every fleet shares this one file, a little
    under both limits. The layout is the one the week-01 fleets already use, so
    `--allowance` may point at their file while any of them still runs."""

    OWNER = (56.0, 5.7 / 60)
    BOT = (28.0, 2.85 / 60)

    def __init__(self, path: Path, clock=time.time):
        self.path, self.clock = Path(path), clock

    def _change(self, bot: str, edit):
        with locked(self.path):
            now = self.clock()
            try:
                book = json.loads(self.path.read_text(encoding="utf-8"))
                book["tokens"], book["ts"], book["bots"]
            except (OSError, ValueError, KeyError, TypeError):
                book = {"tokens": self.OWNER[0] / 2, "ts": now, "bots": {}, "sent": 0}
            mine = book["bots"].setdefault(bot, {"tokens": self.BOT[0], "ts": now})
            for row, (most, rate) in ((book, self.OWNER), (mine, self.BOT)):
                row["tokens"] = min(most, row["tokens"] + max(0.0, now - row["ts"]) * rate)
                row["ts"] = now
            answer = edit(book, mine)
            write_json(self.path, book)
            return answer

    def take(self, bot: str, keep: float = 0.0) -> bool:
        """Spend one order. `keep` leaves that many for more urgent ones, and up
        to three of the bot's own, so an arm still building can always get out."""
        def edit(book, mine):
            if book["tokens"] < 1 + keep or mine["tokens"] < 1 + min(keep, 3):
                return False
            book["tokens"] -= 1
            mine["tokens"] -= 1
            book["sent"] = book.get("sent", 0) + 1
            return True
        return self._change(bot, edit)

    def refused(self, bot: str, reason: str, wait: float) -> None:
        def edit(book, mine):
            row, rate = (mine, self.BOT[1]) if reason.startswith("bot") else (book, self.OWNER[1])
            row["tokens"] = min(row["tokens"], 1 - max(1.0, wait) * rate)
        self._change(bot, edit)


def latest_price(path: str) -> float:
    """Last public print, minutes old at worst. Used for size and strike only."""
    points = request("GET", f"{API}/assets/{path}/prices?window=1d").get("points") or []
    if not points:
        raise ConnectionError(f"no price for {path}")
    return float(points[-1]["price"])


def window(handle: str, start: str, end: str, cls: str) -> dict:
    return request("GET", f"{API}/agents/{handle}/window?from={start}&to={end}&class={cls}")


def tag_audit(handle: str, fetch=request) -> dict:
    """Every order the agent ever had accepted, by the commit its tag names.

    The venue's own `tagged_orders` only counts the tag's format, so orders of
    five different commits still read 100% there. This reads the public log.
    """
    commits, top, bind, after = collections.Counter(), collections.Counter(), "", 0
    while True:
        page = fetch("GET", f"{API}/agents/{handle}/events?after={after}&limit=500&types=order.accepted")
        for event in page.get("items", []):
            order = (event.get("payload") or {}).get("order") or {}
            cid = str(order.get("client_order_id") or "")
            if cid.startswith("mf1:"):
                bind = cid
                continue
            match = TAG.match(cid)
            name = match.group(1) if match else "untagged"
            commits[name] += 1
            if match:
                top[name] = max(top[name], int(match.group(2)))
        nxt = page.get("next_cursor")
        if not nxt or str(nxt) == str(after):
            return {"commits": dict(commits), "top": dict(top), "bind": bind}
        after = nxt


class Agent:
    """One agent's signed calls."""

    def __init__(self, handle: str, key: str, call=request):
        self.handle, self._key, self._call = handle, key, call

    def _do(self, method: str, path: str, body: dict | None = None):
        return self._call(method, API + path, self._key, body)

    def equity(self) -> float:
        value = float(self._do("GET", "/account")["equity"])
        if not math.isfinite(value):
            raise ConnectionError("account has no equity")
        return value

    def positions(self) -> list:
        return [p for p in self._do("GET", "/positions").get("items", []) if float(p["qty"])]

    def instrument(self, symbol: str) -> dict:
        return self._do("GET", f"/instruments/{symbol}")

    def send(self, body: dict, wait: float = 8.0, sleep=time.sleep) -> dict:
        """Place one order and follow it to its end. A lost answer is asked for
        again with the same id and body, which the venue answers with the first
        order, so a retry can never double a position or burn a tag."""
        for attempt in range(4):
            try:
                order = self._do("POST", "/orders", body)["order"]
                break
            except ConnectionError:
                if attempt == 3:
                    raise
            except VenueError as exc:
                if exc.status != 503 or attempt == 3:
                    raise
            sleep(1 + attempt)
        waited = 0.0
        while order["status"] not in FINAL and waited < wait:
            sleep(1)
            waited += 1
            with contextlib.suppress(ConnectionError, VenueError):
                order = self._do("GET", f"/orders/{order['id']}")
                order = order.get("order", order)
        return order
