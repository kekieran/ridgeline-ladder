"""Sandbox entrypoint: hand the bind receipt to the grader, byte for byte.

The live bot is fleet.py, which runs elsewhere. This needs no network, no key
and no clock, so both of the grader's runs write the same file.
"""
import os
import sys
from pathlib import Path

NAME = "PREDICTED.json"


def main() -> int:
    source = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot")) / NAME
    if not source.is_file():
        source = Path(__file__).resolve().parent / NAME
    if not source.is_file():
        print(f"{NAME} is not in this commit; enter an arm's own commit", file=sys.stderr)
        return 1
    target = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")) / NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(source.read_bytes())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
