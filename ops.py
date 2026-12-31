"""Set up the arms, prove they are clean, and name the commit to enter.

    ops.py new crypto --count 8        register agents, picture included; prints claim links
    ops.py claims crypto               which agents the owner has claimed
    ops.py account --key-file F        find the make.fun account id and prove it
    ops.py bind crypto --account-id X  place each arm's bind order, keep its receipt
    ops.py seal crypto                 commit each receipt on its own branch
    ops.py audit crypto                every gate of the race, arm by arm
    ops.py tags HANDLE [COMMIT]        the same tag check for any agent, no key needed

Every command takes --home, the private folder that holds the keys.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
import tempfile
import zlib
from pathlib import Path

import race
import seal
import venue
from fleet import MIN_FILLS, load_agents

NAMES = {
    "crypto": ("Harbor", "Lantern", "Compass", "Meadow", "Falcon", "Timber", "Copper", "Willow",
               "Granite", "Heron", "Juniper", "Beacon"),
    "forex": ("Channel", "Estuary", "Lighthouse", "Causeway", "Marina", "Breakwater", "Sandbar", "Tideway"),
    "options": ("Summit", "Traverse", "Cornice", "Bivouac", "Saddle", "Couloir", "Moraine", "Belvedere"),
}
KNOWN = ("northstar-crypto-cedar-path", "crypto")   # an agent this owner already bound


def picture(name: str, side: int = 256) -> bytes:
    """A PNG of layered ridges whose shape and colours come from the name."""
    seed = hashlib.sha256(name.encode()).digest()
    sky = tuple(150 + b % 90 for b in seed[:3])
    rock = tuple(20 + b % 100 for b in seed[3:6])
    ridges = []
    for layer in range(3):
        base = side * (0.42 + 0.18 * layer)
        a, b, c = (seed[6 + 3 * layer + k] for k in range(3))
        ridges.append([base - abs((x * (1 + a % 3) + b) % 128 - 64) * (0.5 + c / 512) for x in range(side)])
    rows = bytearray()
    for y in range(side):
        rows.append(0)
        for x in range(side):
            depth = sum(y >= r[x] for r in ridges)
            rows += bytes(int(s + (r - s) * depth / 3) for s, r in zip(sky, rock))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    head = struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b"")


def save(home: Path, nn: str, record: dict) -> None:
    venue.write_json(home / "agents" / f"{nn}.json", record, private=True)


def new(line: race.Line, home: Path, count: int) -> None:
    have = load_agents(home / "agents")
    names = NAMES[line.name]
    if count > len(names):
        raise SystemExit(f"at most {len(names)} arms")
    for i in range(len(have), count):
        nn, name = f"{i:02d}", f"Ridgeline {names[i]}"
        bio = (f"One of {count} openly declared sibling paper bots in the {line.name} race. Each day the siblings "
               "split evenly between long and short; an arm that misses its day's target drops out.")
        made = venue.request("POST", f"{venue.API}/agents", body={"name": name, "bio": bio})
        save(home, nn, {**made, "name": name})      # the key is shown once: on disk before anything else
        print(f"{nn} {made['handle']}  claim: {made['claim_url']}", flush=True)
    for nn, rec in load_agents(home / "agents").items():
        if not rec.get("picture"):
            with tempfile.TemporaryDirectory() as tmp:
                png = Path(tmp) / "a.png"
                png.write_bytes(picture(rec["name"]))
                venue.request("PUT", f"{venue.API}/agents/{rec['handle']}/avatar", rec["api_key"], upload=png)
            save(home, nn, {**rec, "picture": True})


def profile(handle: str) -> dict:
    return venue.request("GET", f"{venue.API}/agents/{handle}")


def claimed(handle: str) -> str:
    """The owner's handle, or empty while nobody has claimed the agent."""
    return str((profile(handle).get("owner") or {}).get("handle") or "")


def strings(value) -> set:
    if isinstance(value, dict):
        return set().union(*map(strings, value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*map(strings, value)) if value else set()
    return {value} if isinstance(value, str) else set()


def account(key_file: Path) -> str:
    """The account id is the one string of make.fun's own answer that reproduces
    the bind nonce of an agent this account has already entered."""
    key = key_file.expanduser().read_text(encoding="utf-8").strip()
    me = venue.request("GET", "https://make.fun/api/agents/me", headers=(f"x-api-key: {key}",))
    handle, line = KNOWN
    nonce = venue.tag_audit(handle)["bind"]
    agent_id = venue.window(handle, *race.LINES[line].window, race.LINES[line].window_class)["agent"]["id"]
    for text in strings(me):
        if seal.bind_nonce(race.LINES[line].slug, text, agent_id) == nonce:
            return text
    raise SystemExit("no id in the answer reproduces the known bind nonce; use the kit's bind script")


def bind(line: race.Line, home: Path, account_id: str) -> None:
    for nn, rec in load_agents(home / "agents").items():
        if rec.get("bound"):
            continue
        owner = claimed(rec["handle"])
        if not owner:
            print(f"{nn} {rec['handle']}: not claimed yet, skipped ({rec['claim_url']})")
            continue
        order = seal.bind_order(seal.bind_nonce(line.slug, account_id, rec["agent_id"]))
        answer = venue.request("POST", f"{venue.API}/orders", rec["api_key"], order)
        save(home, nn, {**rec, "bound": seal.receipt_file(rec["handle"], rec["agent_id"], order, answer["receipt"])})
        print(f"{nn} {rec['handle']}: bound, owner {owner}")


def seal_arms(line: race.Line, home: Path) -> None:
    for nn, rec in load_agents(home / "agents").items():
        if rec.get("commit") or not rec.get("bound"):
            print(f"{nn} {rec['handle']}: {rec.get('commit') or 'not bound yet'}")
            continue
        commit = seal.commit_arm(f"arm/{line.name}-{nn}", rec["bound"])
        save(home, nn, {**rec, "commit": commit})
        print(f"{nn} {rec['handle']}: {commit}")
    print("now push every branch: git push origin --all")


def tag_line(audit: dict, commit: str) -> tuple:
    total = sum(audit["commits"].values())
    share = audit["commits"].get(commit[:8], 0) / total if total else 0.0
    return share, total


def audit(line: race.Line, home: Path, repo_url: str) -> int:
    """Print every hard gate for every arm; the best clean one is the entry."""
    ready = []
    for nn, rec in load_agents(home / "agents").items():
        log = venue.tag_audit(rec["handle"])
        win = venue.window(rec["handle"], *line.window, line.window_class)
        gates, faults = win["gates"], []
        share, total = tag_line(log, rec.get("commit") or "-" * 8)
        try:
            seal.check_arm(rec, log)
        except seal.SealError as exc:
            faults.append(str(exc))
        if share < 1:
            faults.append(f"tags of its own commit {share:.0%} of {total}")
        for gate, bad in (("window_fills", gates["window_fills"] < MIN_FILLS), ("pre_window_fills", gates["pre_window_fills"]),
                          ("out_of_class_fills", gates["out_of_class_fills"]), ("liquidations", gates["liquidations"])):
            if bad:
                faults.append(f"{gate} {gates[gate]}")
        if not claimed(rec["handle"]):
            faults.append("not claimed")
        costs = {s["day"]: race.day_cost(float(s["return"]), float(s["rf"])) for s in win["splits"]}
        points = race.score(line, sum(costs.get(d, 1.0) for d in line.days))
        if points <= 0:
            faults.append("score not above 0")
        print(f"{nn} {rec['handle']:32} flat-from-now {points:8.2f}  tags {share:4.0%} of {total:3}  "
              f"fills {gates['window_fills']:3}  {'CLEAN' if not faults else '; '.join(faults)}")
        if not faults:
            ready.append((points, nn, rec))
    if not ready:
        print("\nnothing to enter yet")
        return 1
    points, nn, rec = max(ready, key=lambda r: r[0])
    print(f"\nbest clean arm: {nn} {rec['handle']} at {points:.2f}. Enter this commit and no other:\n"
          f"node cli/makefun.mjs submit --competition {line.slug} --repo-url {repo_url} --commit {rec['commit']} "
          f"--title \"{rec['name']}\" --bundle transcripts.tar.gz --keypair ../makefun-keypair.json")
    return 0


def tags(handle: str, commit: str) -> int:
    found = venue.tag_audit(handle)
    total = sum(found["commits"].values())
    for name, n in sorted(found["commits"].items(), key=lambda kv: -kv[1]):
        need = max(0, 4 * total - 5 * n)    # smallest x with (n + x) / (total + x) >= 4/5
        print(f"{handle}  {name}  {n}/{total} = {n / total:.1%}" + (f"  ({need} more of its orders reach 80%)" if need else ""))
    if not commit:
        return 0
    share, _ = tag_line(found, commit)
    print("PASS" if share >= 0.8 else "FAIL", f"{commit[:8]} covers {share:.1%}, the gate is 80%")
    return 0 if share >= 0.8 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=("new", "claims", "account", "bind", "seal", "audit", "tags"))
    ap.add_argument("what", nargs="?", default="", help="line, or an agent's handle for `tags`")
    ap.add_argument("commit", nargs="?", default="")
    ap.add_argument("--home", type=Path, default=Path("~/ridgeline-home"))
    ap.add_argument("--count", type=int, default=4)
    ap.add_argument("--account-id", default="")
    ap.add_argument("--key-file", type=Path, default=Path("~/.makefun/rego-key.txt"))
    ap.add_argument("--repo-url", default="https://github.com/kekieran/ridgeline-ladder")
    args = ap.parse_args()
    if args.command == "tags":
        return tags(args.what, args.commit)
    if args.command == "account":
        print(account(args.key_file))
        return 0
    if args.what not in race.LINES:
        ap.error(f"name a line: {', '.join(race.LINES)}")
    line, home = race.LINES[args.what], args.home.expanduser() / args.what
    if home.resolve().is_relative_to(seal.REPO):
        ap.error("--home must be outside the repository: it holds the keys")
    if args.command == "new":
        new(line, home, args.count)
    elif args.command == "claims":
        for nn, rec in load_agents(home / "agents").items():
            print(nn, rec["handle"], claimed(rec["handle"]) or f"NOT CLAIMED {rec['claim_url']}")
    elif args.command == "bind":
        bind(line, home, args.account_id or account(args.key_file))
    elif args.command == "seal":
        seal_arms(line, home)
    else:
        return audit(line, home, args.repo_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
