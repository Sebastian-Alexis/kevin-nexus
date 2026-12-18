"""Run one task on the computer behind a KEVIN device.

    python -m kevin "open the calculator and compute 17 * 23" --device http://127.0.0.1:8080
"""
import argparse
import json
import os
import sys

from .agent import run
from .device import Device
from .planner import Planner


def load_key(path):
    """FIREWORKS_API_KEY wins; else the first line of the key file."""
    key = os.environ.get("FIREWORKS_API_KEY")
    if key:
        return key.strip()
    try:
        with open(os.path.expanduser(path)) as f:
            return f.readline().strip()
    except OSError:
        sys.exit(f"no Fireworks key: set FIREWORKS_API_KEY or put it in {path}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m kevin", description=__doc__.splitlines()[0])
    p.add_argument("task")
    p.add_argument("--device", default=os.environ.get("KEVIN_DEVICE", "http://127.0.0.1:8080"))
    p.add_argument("--max-turns", type=int, default=30)
    p.add_argument("--save-dir", help="keep every turn's frame and an events.jsonl here")
    p.add_argument("--key-file", default="~/.config/fireworks/key")
    p.add_argument("--no-gate", action="store_true", help="press Enter on typed text without the focus check")
    a = p.parse_args(argv)
    result = run(a.task, Device(a.device), Planner(load_key(a.key_file)), max_turns=a.max_turns,
                 save_dir=a.save_dir, gate=not a.no_gate)
    result.pop("steps")   # already printed line by line
    print(json.dumps(result))
    return 0 if result["done"] else 1


if __name__ == "__main__":
    sys.exit(main())
