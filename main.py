"""Sandbox entrypoint: copy PREDICTED.json from the repo root to /output.

Live trading runs outside the sandbox via bot.py; this program is offline
and writes nothing else. The output directory is never removed.
"""

import os
import shutil
import sys
from pathlib import Path


def main():
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(bot_dir / "PREDICTED.json", output_dir / "PREDICTED.json")
    except OSError as exc:
        print(f"PREDICTED.json could not be copied from {bot_dir}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
