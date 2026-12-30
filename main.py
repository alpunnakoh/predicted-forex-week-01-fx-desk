"""Sandbox entrypoint for predicted-forex-week-01 (program/v1, stdlib only).

Copies PREDICTED.json from the repository root (/bot) to
/output/PREDICTED.json byte-identically. The live forex bot runs on the
entrant's own infrastructure (python/bot.py); this sandbox runs offline
with env_secrets: false and nothing else it writes is scored.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"
    try:
        shutil.copyfile(src, dst)
    except OSError as exc:
        print(f"PREDICTED.json could not be copied from {bot_dir}: {exc}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
