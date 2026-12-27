#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-perps-week-01.

The grading sandbox is network-isolated and holds no secrets; the only
scored artefact it produces is PREDICTED.json, the bind-by-receipt file
linking this entry to the fresh predicted.gg agent.  Live trading runs on
our own machine (bot.py), never in the sandbox.
"""

import os
import shutil
import sys
from pathlib import Path


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    source = bot_dir / "PREDICTED.json"
    if not source.exists():  # local run from the repo root
        source = Path(__file__).resolve().parent / "PREDICTED.json"
    output_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, output_dir / "PREDICTED.json")
    print("PREDICTED.json copied to output")
    return 0


if __name__ == "__main__":
    sys.exit(main())
