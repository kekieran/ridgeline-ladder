"""Bind an agent to an entry, and pin its orders to the one commit that is entered.

Order of events, which nothing here lets you change:
  1. the code is committed,
  2. the agent's bind receipt is committed on top of it, on the arm's own branch,
  3. only then may the agent trade, tagged with that commit,
  4. that same commit is what gets submitted.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

RECEIPT_FILE = "PREDICTED.json"
REPO = Path(__file__).resolve().parent


class SealError(RuntimeError):
    pass


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    digest = hashlib.sha256(f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}".encode()).digest()
    return "mf1:" + base64.b32encode(digest).decode().lower().rstrip("=")[:40]


def bind_order(nonce: str) -> dict:
    """A resting bid at $1 for a ten-thousandth of a coin. It never fills.

    `extended_hours` is spelled out although false is its default: the venue
    hashes the order with that default filled in, and the entry has to match."""
    return {"client_order_id": nonce, "symbol": "BTC-USD", "asset_class": "crypto", "side": "buy",
            "type": "limit", "limit_price": "1", "qty": "0.0001", "time_in_force": "gtc",
            "extended_hours": False}


def receipt_file(handle: str, agent_id: str, order: dict, receipt: dict) -> str:
    """The text of PREDICTED.json, refused here if make.fun would refuse it."""
    if receipt.get("client_order_id") != order["client_order_id"]:
        raise SealError("the receipt names another order")
    if receipt.get("agent_id") != agent_id:
        raise SealError("the receipt names another agent")
    if receipt.get("body_hash") != hashlib.sha256(canonical(order)).hexdigest():
        raise SealError("the receipt's body_hash is not this order's")
    return json.dumps({"handle": handle, "order": order, "receipt": receipt}, separators=(",", ":")) + "\n"


def git(*args: str, repo: Path = REPO, stdin: str | None = None, env: dict | None = None) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], input=stdin, capture_output=True, text=True,
                          encoding="utf-8", env={**os.environ, **(env or {})})
    if done.returncode:
        raise SealError(f"git {args[0]}: {done.stderr.strip()[:300]}")
    return done.stdout.strip()


def code_of(commit: str, repo: Path = REPO) -> dict:
    """path -> blob for everything a commit ships except the bind receipt."""
    out = {}
    for row in git("ls-tree", "-r", commit, repo=repo).splitlines():
        meta, path = row.split("\t", 1)
        if path != RECEIPT_FILE:
            out[path] = meta.split()[2]
    return out


def require_clean(repo: Path = REPO) -> None:
    dirty = git("status", "--porcelain", repo=repo)
    if dirty:
        raise SealError("uncommitted files; commit or remove them first:\n" + dirty)


def commit_arm(branch: str, text: str, repo: Path = REPO) -> str:
    """Commit the receipt on top of HEAD as `branch`, leaving the checkout alone."""
    require_clean(repo)
    head = git("rev-parse", "HEAD", repo=repo)
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        blob = git("hash-object", "-w", "--stdin", repo=repo, stdin=text)
        git("read-tree", head, repo=repo, env=env)
        git("update-index", "--add", "--cacheinfo", f"100644,{blob},{RECEIPT_FILE}", repo=repo, env=env)
        tree = git("write-tree", repo=repo, env=env)
    commit = git("commit-tree", tree, "-p", head, "-m", f"Bind {branch}", repo=repo)
    git("update-ref", f"refs/heads/{branch}", commit, "", repo=repo)   # "" = must not exist yet
    return commit


def check_arm(record: dict, orders: dict, repo: Path = REPO, need_push: bool = True) -> None:
    """Refuse to trade unless the running code, the commit, the agent and every
    order it has already sent are one and the same entry."""
    commit, handle = record.get("commit") or "", record["handle"]
    if len(commit) != 40:
        raise SealError(f"{handle}: no commit yet, run `ops.py seal`")
    require_clean(repo)
    if code_of(commit, repo) != code_of("HEAD", repo):
        raise SealError(f"{handle}: the checked-out code is not the code of {commit[:8]}")
    bound = json.loads(git("show", f"{commit}:{RECEIPT_FILE}", repo=repo))
    if bound["handle"] != handle or bound["receipt"]["agent_id"] != record["agent_id"]:
        raise SealError(f"{handle}: {commit[:8]} binds another agent")
    if orders["bind"] != bound["order"]["client_order_id"]:
        raise SealError(f"{handle}: the venue shows another bind order")
    foreign = {c: n for c, n in orders["commits"].items() if c != commit[:8]}
    if foreign:
        raise SealError(f"{handle}: orders already sent under {foreign}, not {commit[:8]}")
    if need_push and not git("branch", "-r", "--contains", commit, repo=repo):
        raise SealError(f"{handle}: {commit[:8]} is not pushed; an unpushed commit cannot be entered")
